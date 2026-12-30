#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Deep Audit Full-Text Deep Audit with Pluggable Cloud/Local PaperSource Interface

Design Goals:
1. Copyright & repo isolation: paywalled PDFs stay in private cloud storage (e.g. Dropbox) or a local inbox, never committed to Git;
   the script fetches and extracts text ephemerally in memory/temp space and outputs only structured review JSON and deep_audit_digest.md.
2. Unified PaperSource interface:
   - local   : Local directory (quick testing / local runs)
   - dropbox : Dropbox REST API v2 (pure stdlib urllib with Refresh Token -> Access Token exchange)
   - Extending to Google Drive / S3 / R2 / WebDAV only requires implementing list_papers() and download_bytes().
3. Integrates with Adversarial Triage: matches filenames by pitchId or DOI to 01_pitches.json and 02_critiques.json,
   carrying forward Q1..Q3 blocking questions into full-text verification; also supports standalone review of unmatched PDFs.

Examples:
  # Local test
  python3 scripts/run_deep_audit.py --source local --inbox ./papers_inbox --triage-dir triage/2026-W52 --output-dir deep_audit/2026-W52
  # Dropbox mode (with DROPBOX_REFRESH_TOKEN + DROPBOX_APP_KEY + DROPBOX_APP_SECRET or DROPBOX_ACCESS_TOKEN)
  python3 scripts/run_deep_audit.py --source dropbox --dropbox-path /LabWeeklyLiteratureDigest/papers_inbox --triage-dir triage/latest --output-dir deep_audit/2026-W52
"""

from __future__ import annotations

import abc
import argparse
import base64
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import run_triage_pipeline as rtp  # noqa: E402
import validate_triage as vt  # noqa: E402

try:
    import fetch_methods as fm  # noqa: E402
except Exception:
    fm = None

SUPPORTED_EXTS = {".pdf", ".txt", ".md", ".xml"}
VALID_BUILD_DECISIONS = {"ready_for_build", "needs_kernel_rfc", "deferred", "rejected"}


@dataclass
class PaperFileRef:
    file_id: str
    name: str
    ext: str
    content_hash: str  # provider hash or sha256


class PaperSource(abc.ABC):
    """Pluggable storage interface for full-text papers (Local, Dropbox, future GDrive/S3)."""

    @abc.abstractmethod
    def list_papers(self) -> List[PaperFileRef]:
        raise NotImplementedError

    @abc.abstractmethod
    def download_bytes(self, ref: PaperFileRef) -> bytes:
        raise NotImplementedError


class LocalDirSource(PaperSource):
    def __init__(self, inbox_dir: Path) -> None:
        self.inbox_dir = inbox_dir

    def list_papers(self) -> List[PaperFileRef]:
        if not self.inbox_dir.exists():
            return []
        refs: List[PaperFileRef] = []
        for p in sorted(self.inbox_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                h = hashlib.sha256(p.read_bytes()).hexdigest()
                refs.append(PaperFileRef(file_id=str(p), name=p.name, ext=p.suffix.lower(), content_hash=h))
        return refs

    def download_bytes(self, ref: PaperFileRef) -> bytes:
        return Path(ref.file_id).read_bytes()


class DropboxSource(PaperSource):
    """Pure-stdlib Dropbox API v2 adapter (supports Access Token or OAuth2 Refresh Token)."""

    def __init__(
        self,
        folder_path: str,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        app_key: Optional[str] = None,
        app_secret: Optional[str] = None,
        timeout_sec: int = 60,
    ) -> None:
        self.folder_path = "" if folder_path in ("", "/") else ("/" + folder_path.lstrip("/"))
        self.timeout_sec = timeout_sec
        if refresh_token and app_key and app_secret:
            self.access_token = self._exchange_refresh_token(refresh_token, app_key, app_secret)
        elif access_token:
            self.access_token = access_token.strip()
        else:
            raise RuntimeError(
                "DropboxSource requires DROPBOX_ACCESS_TOKEN or "
                "(DROPBOX_REFRESH_TOKEN + DROPBOX_APP_KEY + DROPBOX_APP_SECRET)."
            )

    def _exchange_refresh_token(self, refresh_token: str, app_key: str, app_secret: str) -> str:
        url = "https://api.dropboxapi.com/oauth2/token"
        data = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": refresh_token}).encode("utf-8")
        basic = base64.b64encode(f"{app_key}:{app_secret}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("Dropbox OAuth2 refresh did not return access_token.")
        return token

    def list_papers(self) -> List[PaperFileRef]:
        url = "https://api.dropboxapi.com/2/files/list_folder"
        body = json.dumps({"path": self.folder_path, "recursive": False}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        refs: List[PaperFileRef] = []
        for entry in data.get("entries", []):
            if entry.get(".tag") != "file":
                continue
            name = entry.get("name", "")
            ext = Path(name).suffix.lower()
            if ext not in SUPPORTED_EXTS:
                continue
            refs.append(
                PaperFileRef(
                    file_id=entry.get("path_lower") or entry.get("id", ""),
                    name=name,
                    ext=ext,
                    content_hash=entry.get("content_hash") or entry.get("rev", ""),
                )
            )
        return sorted(refs, key=lambda r: r.name)

    def download_bytes(self, ref: PaperFileRef) -> bytes:
        url = "https://content.dropboxapi.com/2/files/download"
        api_arg = json.dumps({"path": ref.file_id})
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self.access_token}", "Dropbox-API-Arg": api_arg},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            return resp.read()


def build_paper_source(args: argparse.Namespace) -> PaperSource:
    if args.source == "local":
        if not args.inbox:
            raise RuntimeError("--inbox is required when --source local")
        return LocalDirSource(Path(args.inbox))
    if args.source == "dropbox":
        return DropboxSource(
            folder_path=args.dropbox_path or os.environ.get("DROPBOX_INBOX_PATH", "/LabWeeklyLiteratureDigest/papers_inbox"),
            access_token=os.environ.get("DROPBOX_ACCESS_TOKEN"),
            refresh_token=os.environ.get("DROPBOX_REFRESH_TOKEN"),
            app_key=os.environ.get("DROPBOX_APP_KEY"),
            app_secret=os.environ.get("DROPBOX_APP_SECRET"),
        )
    raise ValueError(f"Unsupported paper source: {args.source}")


def extract_full_text(raw_bytes: bytes, ext: str, max_chars: int = 28000) -> str:
    ext = ext.lower()
    if ext in (".txt", ".md"):
        text = raw_bytes.decode("utf-8", errors="replace")
    elif ext == ".xml":
        if fm is not None:
            text = fm.extract_methods_from_xml(raw_bytes, max_words=4000)
        else:
            text = re.sub(r"<[^>]+>", " ", raw_bytes.decode("utf-8", errors="replace"))
    elif ext == ".pdf":
        text = _extract_pdf_text(raw_bytes)
    else:
        raise ValueError(f"Unsupported extension: {ext}")

    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        half = max_chars // 2
        text = text[:half] + "\n\n...[TRUNCATED MIDDLE]...\n\n" + text[-half:]
    return text


def _extract_pdf_text(raw_bytes: bytes) -> str:
    # 1) Try pypdf / PyPDF2 if installed
    for mod_name in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(mod_name)
            reader = mod.PdfReader(io.BytesIO(raw_bytes))
            pages = [(p.extract_text() or "") for p in reader.pages]
            joined = "\n".join(pages).strip()
            if joined:
                return joined
        except Exception:
            pass

    # 2) Fallback to pdftotext CLI (poppler-utils)
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        with tempfile.TemporaryDirectory() as td:
            pdf_path = Path(td) / "paper.pdf"
            pdf_path.write_bytes(raw_bytes)
            res = subprocess.run([pdftotext, str(pdf_path), "-"], capture_output=True, text=True, check=True)
            if res.stdout.strip():
                return res.stdout

    raise RuntimeError("PDF extraction failed: install 'pypdf' or 'poppler-utils' (pdftotext), or upload .md/.txt.")


def match_stage2a_context(
    filename: str,
    pitches: List[Dict[str, Any]],
    critiques_by_id: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    fname_norm = re.sub(r"[^a-z0-9]+", "", filename.lower())
    for p in pitches:
        pid = (p.get("pitchId") or "").lower()
        pid_norm = re.sub(r"[^a-z0-9]+", "", pid)
        if pid_norm and pid_norm in fname_norm:
            return p, critiques_by_id.get(p["pitchId"])
        doi = ((p.get("sourceApiRef") or {}).get("doi") or "").lower()
        doi_norm = re.sub(r"[^a-z0-9]+", "", doi)
        if doi_norm and len(doi_norm) >= 8 and doi_norm in fname_norm:
            return p, critiques_by_id.get(p["pitchId"])
    return None, None


def validate_deep_extraction(data: Any) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, dict):
        return ["Deep extraction must be a JSON object."]
    for k in ("title", "mvpSpec", "summary"):
        if not data.get(k) or not isinstance(data.get(k), str):
            errors.append(f"Missing non-empty string '{k}'.")
    if not isinstance(data.get("verifiedBiochemRules"), list) or not data["verifiedBiochemRules"]:
        errors.append("Missing non-empty list 'verifiedBiochemRules'.")
    if not isinstance(data.get("resolvedQuestions"), list):
        errors.append("Missing list 'resolvedQuestions'.")
    wc = vt.count_english_words(data.get("summary", ""))
    if wc > 300:
        errors.append(f"summary is {wc} words (limit <= 300).")
    return errors


def validate_deep_verdict(data: Any) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, dict):
        return ["Deep verdict must be a JSON object."]
    if not vt.is_valid_score_1_to_5(data.get("deepScore")):
        errors.append(f"deepScore must be integer 1..5 (got {data.get('deepScore')!r}).")
    if data.get("buildDecision") not in VALID_BUILD_DECISIONS:
        errors.append(f"Invalid buildDecision {data.get('buildDecision')!r}.")
    rub = data.get("rubric")
    if not isinstance(rub, dict):
        errors.append("Missing 'rubric' object.")
    else:
        for k in vt.RUBRIC_KEYS:
            if not vt.is_valid_score_1_to_5(rub.get(k)):
                errors.append(f"rubric.{k} must be integer 1..5.")
    rat = data.get("rationale", "")
    if not rat or not isinstance(rat, str):
        errors.append("Missing non-empty 'rationale'.")
    elif vt.count_english_words(rat) > 120:
        errors.append(f"rationale exceeds 120 English words ({vt.count_english_words(rat)}).")
    return errors


def run_validated_object(
    stage_name: str,
    client: rtp.LLMClient,
    system_prompt: str,
    user_prompt: str,
    validator,
    max_retries: int,
    logger: logging.Logger,
) -> Dict[str, Any]:
    current_prompt = user_prompt
    error_history: List[str] = []
    for attempt in range(1, max_retries + 2):
        logger.info("[%s] Calling %s (%s) attempt %d/%d...", stage_name, client.provider, client.model, attempt, max_retries + 1)
        raw = client.generate(system_prompt, current_prompt, logger)
        text = raw.strip()
        m = rtp.FENCE_RE.search(text)
        if m:
            text = m.group(1).strip()
        try:
            parsed = json.loads(text)
        except Exception:
            s, e = text.find("{"), text.rfind("}")
            parsed = json.loads(text[s : e + 1]) if (s != -1 and e > s) else None
        errors = validator(parsed) if parsed is not None else ["Output was not a valid JSON object."]
        if not errors:
            return parsed
        logger.warning("[%s] Validation failed: %s", stage_name, "; ".join(errors[:4]))
        if attempt > max_retries:
            raise RuntimeError(f"{stage_name} failed validation: {errors}")
        error_history.append(f"Attempt {attempt}: " + "; ".join(errors[:6]))
        hist_block = (
            "\n\nEARLIER ATTEMPT ERRORS (DO NOT RE-INTRODUCE):\n"
            + "\n".join(f"- {h}" for h in error_history[:-1])
            if len(error_history) > 1
            else ""
        )
        current_prompt = (
            f"{user_prompt}\n\nPREVIOUS OUTPUT FAILED VALIDATION:\n"
            + "\n".join(f"- {e}" for e in errors)
            + hist_block
            + f"\nReturn ONLY the corrected valid JSON object.\nPrevious:\n{raw[:4000]}"
        )
    raise RuntimeError(f"{stage_name} exhausted retries")


def render_deep_digest(records: List[Dict[str, Any]], label: str) -> str:
    records_sorted = sorted(
        records,
        key=lambda r: (
            r["verdict"].get("buildDecision") == "ready_for_build",
            int(r["verdict"].get("deepScore", 0)),
        ),
        reverse=True,
    )
    lines = [
        f"# Full-Text Deep Audit Digest ({label})",
        "",
        f"> Generated: {dt.datetime.now().strftime('%Y-%m-%d %H:%M')} | Audited Papers: {len(records_sorted)} | "
        f"Ready for Build: {sum(1 for r in records_sorted if r['verdict'].get('buildDecision') == 'ready_for_build')}",
        "",
    ]
    for idx, rec in enumerate(records_sorted, start=1):
        ext = rec["extraction"]
        ver = rec["verdict"]
        rub = ver.get("rubric", {})
        lines.append(f"## {idx}. [{ver['buildDecision'].upper()}] {ext.get('title', rec['fileName'])}")
        lines.append(
            f"- **Source File**: `{rec['fileName']}` | **Matched Pitch**: `{rec.get('pitchId') or 'standalone'}` | "
            f"**Deep Score**: `{ver.get('deepScore')}/5` | "
            f"**Rubric**: Clarity `{rub.get('biochemClarity')}`, Kernel `{rub.get('kernelReadiness')}`, "
            f"Demand `{rub.get('userDemand')}`, Safety `{rub.get('maintenanceSafety')}`"
        )
        lines.append(f"- **Verified Wet-Lab Rules**: {'; '.join(ext.get('verifiedBiochemRules', []))}")
        if ext.get("resolvedQuestions"):
            q_str = " ; ".join(
                f"{q.get('id', 'Q')}: {q.get('answer', '')} ({q.get('sectionRef', 'N/A')})"
                for q in ext["resolvedQuestions"]
            )
            lines.append(f"- **Resolved Q&A from Full Text**: {q_str}")
        lines.append(f"- **MVP Plugin Spec**: {ext.get('mvpSpec', '')}")
        lines.append(f"- **Deep Auditor Verdict**: {ver.get('rationale', '')}")
        lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Deep Audit Full-Text Deep Audit (Local / Dropbox)")
    parser.add_argument("--source", choices=["local", "dropbox"], default="local")
    parser.add_argument("--inbox", help="Local inbox directory (for --source local)")
    parser.add_argument("--dropbox-path", help="Dropbox folder path (for --source dropbox, e.g. /LabWeeklyLiteratureDigest/papers_inbox)")
    parser.add_argument("--triage-dir", help="Optional Adversarial Triage triage directory containing 01_pitches.json & 02_critiques.json")
    parser.add_argument("--output-dir", required=True, help="Directory for deep_audit_results.json and deep_audit_digest.md")
    parser.add_argument("--seen-state", help="Optional JSON file tracking already-audited file hashes")
    parser.add_argument("--reviewed-db", help="Path to unified reviewed_papers.json shared with Adversarial Triage")
    parser.add_argument("--force", action="store_true", help="Re-audit even if file hash was already processed")
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--searcher-provider")
    parser.add_argument("--searcher-model")
    parser.add_argument("--auditor-provider")
    parser.add_argument("--auditor-model")
    parser.add_argument("--log-file")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logger = rtp.setup_logger(Path(args.log_file) if args.log_file else None, args.log_level)
    source = build_paper_source(args)
    paper_refs = source.list_papers()
    if not paper_refs:
        logger.info("No supported papers (.pdf/.md/.txt/.xml) found in %s source.", args.source)
        return 0

    seen_path = Path(args.seen_state) if args.seen_state else None
    seen_map: Dict[str, str] = {}
    if seen_path and seen_path.exists():
        seen_map = json.loads(seen_path.read_text(encoding="utf-8"))

    reviewed_path = Path(args.reviewed_db) if args.reviewed_db else None
    reviewed_db = rtp.load_reviewed_db(reviewed_path)
    audited_hashes = {
        e.get("file_hash") for e in reviewed_db.values()
        if e.get("stage2b_reviewed") and e.get("file_hash")
    }

    pending = [
        r for r in paper_refs
        if args.force or (seen_map.get(r.name) != r.content_hash and r.content_hash not in audited_hashes)
    ]
    if not pending:
        logger.info("SKIP: all %d paper(s) in inbox already deep-audited. 0 LLM tokens spent.", len(paper_refs))
        return 0

    pitches: List[Dict[str, Any]] = []
    critiques_by_id: Dict[str, Dict[str, Any]] = {}
    if args.triage_dir:
        tdir = Path(args.triage_dir)
        if (tdir / "01_pitches.json").exists():
            pitches = vt.load_json(tdir / "01_pitches.json")
        if (tdir / "02_critiques.json").exists():
            critiques_by_id = {c["pitchId"]: c for c in vt.load_json(tdir / "02_critiques.json")}

    searcher = rtp.build_client("searcher", args.searcher_provider, args.searcher_model)
    auditor = rtp.build_client("auditor", args.auditor_provider, args.auditor_model)

    results: List[Dict[str, Any]] = []
    for ref in pending:
        logger.info("Processing [%s] (%s)...", ref.name, args.source)
        raw_bytes = source.download_bytes(ref)
        full_text = extract_full_text(raw_bytes, ref.ext)
        pitch, critique = match_stage2a_context(ref.name, pitches, critiques_by_id)
        pid = pitch["pitchId"] if pitch else None

        step_s_prompt = (
            "Task: Perform a full-text wet-lab technical extraction for LabWeeklyLiteratureDigest.\n"
            "Rules:\n"
            "- Extract ONLY concrete, verifiable wet-lab parameters (exact sequences, overhangs, lengths, enzymes, "
            "buffers, mismatch tolerances, edge-case failure modes) directly from the Full Text.\n"
            "- Answer any Adversarial Triage blocking questions (`Q1..Q3`) below with exact section/figure/table citations; "
            "if still absent, state 'NOT REPORTED IN FULL TEXT'. NEVER fabricate parameters.\n"
            "- Write strictly in English; `summary` <= 300 English words. Output ONLY a valid JSON object:\n"
            '{"title":"...","verifiedBiochemRules":["..."],"resolvedQuestions":[{"id":"Q1","answer":"...","sectionRef":"Methods / Fig 2"}],'
            '"mvpSpec":"Concrete implementable wet-lab designer spec","limitations":["..."],"summary":"<= 300 words"}\n\n'
            f"Adversarial Triage Pitch (if matched): {json.dumps(pitch, ensure_ascii=False)}\n"
            f"Adversarial Triage Critique Q1..Q3 (if matched): {json.dumps(critique, ensure_ascii=False)}\n\n"
            f"Full Text ({ref.name}):\n{full_text}"
        )
        extraction = run_validated_object(
            f"deep_extract:{ref.name}",
            searcher,
            rtp.SEARCHER_SYSTEM,
            step_s_prompt,
            validate_deep_extraction,
            args.max_retries,
            logger,
        )

        step_a_prompt = (
            "Task: As the independent LabWeeklyLiteratureDigest Deep Auditor (Study Section), audit this full-text technical extraction.\n"
            "Rules:\n"
            "- Enforce the Wet-Lab Experimental Design Hard Scope Gate (pure bioinformatics/AI-only -> deepScore=1, rejected).\n"
            "- Verify whether Adversarial Triage blocking questions were truly resolved with concrete full-text parameters.\n"
            "- Output `deepScore` (integer 1..5, 5=best), 4-dim `rubric` (1..5), `buildDecision` "
            '("ready_for_build" | "needs_kernel_rfc" | "deferred" | "rejected"), and `rationale` (<= 120 English words).\n'
            "- Output ONLY a valid JSON object:\n"
            '{"deepScore":4,"rubric":{"biochemClarity":5,"kernelReadiness":4,"userDemand":4,"maintenanceSafety":4},'
            '"buildDecision":"ready_for_build","blockingRisks":["..."],"rationale":"<= 120 words"}\n\n'
            f"Adversarial Triage Critique (if matched): {json.dumps(critique, ensure_ascii=False)}\n"
            f"Full-Text Extraction:\n{json.dumps(extraction, ensure_ascii=False)}"
        )
        verdict = run_validated_object(
            f"deep_audit:{ref.name}",
            auditor,
            rtp.AUDITOR_SYSTEM,
            step_a_prompt,
            validate_deep_verdict,
            args.max_retries,
            logger,
        )

        results.append(
            {
                "fileName": ref.name,
                "source": args.source,
                "pitchId": pid,
                "contentHash": ref.content_hash,
                "extraction": extraction,
                "verdict": verdict,
            }
        )
        seen_map[ref.name] = ref.content_hash
        if reviewed_path:
            p_doi = ((pitch or {}).get("sourceApiRef") or {}).get("doi")
            p_title = (pitch or {}).get("title") or extraction.get("title") or ref.name
            pk = rtp.paper_key(p_doi, p_title)
            entry = reviewed_db.get(pk, {})
            entry.update({
                "title": p_title,
                "doi": p_doi or entry.get("doi", ""),
                "pitchId": pid or entry.get("pitchId"),
                "stage2b_reviewed": True,
                "stage2b_date": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
                "stage2b_decision": verdict.get("buildDecision"),
                "stage2b_score": verdict.get("deepScore"),
                "source_file": ref.name,
                "file_hash": ref.content_hash,
            })
            reviewed_db[pk] = entry

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "deep_audit_results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    digest_md = render_deep_digest(results, out_dir.resolve().name)
    (out_dir / "deep_audit_digest.md").write_text(digest_md, encoding="utf-8")

    if seen_path:
        seen_path.parent.mkdir(parents=True, exist_ok=True)
        seen_path.write_text(json.dumps(seen_map, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if reviewed_path:
        rtp.save_reviewed_db(reviewed_path, reviewed_db)
        logger.info("Updated reviewed ledger (%d total papers) -> %s", len(reviewed_db), reviewed_path)

    logger.info("DONE: deep-audited %d paper(s) -> %s", len(results), out_dir / "deep_audit_digest.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())