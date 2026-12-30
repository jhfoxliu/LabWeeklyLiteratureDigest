#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Adversarial Screening & Report Orchestrator (Pure Python Stdlib)

Pipeline:
  candidates/latest.jsonl
    -> Step 1: Searcher (Selects highest-signal papers for the lab, <= 300w) -> 01_pitches.json  -> validate_digest
    -> Optional: fetch_methods.py (OA XML Methods excerpt for selected papers, fail-safe)
    -> Step 2: Auditor  (Independent critical review, 1..5, <= 150w)        -> 02_critiques.json -> validate_digest
    -> Step 3: Searcher (1-Round Evidence Check / Rebuttal, <= 200w)        -> 03_rebuttals.json -> validate_digest
    -> Step 4: Auditor  (Final Verdict 1..5 + 4-dim rubric, <= 100w)        -> 04_verdict.json   -> validate_digest
    -> Deterministic digest.md & digest.html rendering (0 LLM tokens)

Supported model providers (zero third-party deps, pure urllib):
  - gemini : Google Gemini REST API (GEMINI_API_KEY)
  - openai : OpenAI-compatible Chat Completions API (OPENAI_API_KEY + optional OPENAI_BASE_URL)
  Supports separate providers or models for Searcher and Auditor cross-review:
    LLM_PROVIDER / LLM_MODEL (shared default)
    SEARCHER_PROVIDER / SEARCHER_MODEL (optional override)
    AUDITOR_PROVIDER  / AUDITOR_MODEL  (optional override)
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paper_identity import paper_key
from ledger import read_ledger, reconcile_batch, write_json
import validate_digest as vd
import security_gates as sg

try:
    import fetch_methods as fm
except Exception:
    fm = None


DEFAULT_GEMINI_SEARCHER_MODEL = "gemini-helium"
DEFAULT_GEMINI_AUDITOR_MODEL = "gemini-4-neon"
DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

def setup_logger(log_file: Optional[Path], level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("lab_digest_pipeline")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger


def candidate_paper_key(rec: Dict[str, Any]) -> str:
    """Return the stable internal paper key computed at enrollment (unaffected by display title truncation)."""
    existing = str(rec.get("_paper_key") or "").strip()
    if existing:
        return existing
    return paper_key(rec.get("doi"), rec.get("title"), rec.get("pmid"))


def load_reviewed_db(path):
    return read_ledger(path)


def save_reviewed_db(path, db):
    if path:
        write_json(path, db, sort_keys=True)


load_pending_queue = read_ledger
load_quarantined_db = read_ledger
save_quarantined_db = save_reviewed_db


def save_pending_queue(path, queue):
    if path:
        write_json(path, queue)


def compute_report_id(processed_keys: List[str]) -> str:
    """Deterministic logical report ID derived solely from sorted processed paper keys."""
    canonical = "\n".join(sorted({str(k).strip() for k in processed_keys if str(k).strip()}))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"digest_{digest}"


def is_transient_gate_failure(reason: str) -> bool:
    """Distinguish transient Watchdog/API errors (delayed retry) from permanent security rejections (quarantine)."""
    r = (reason or "").lower()
    if any(tok in r for tok in ("suspect_injection", "canary", "prompt_leak", "injection")):
        return False
    return any(
        tok in r
        for tok in (
            "watchdog_api_error",
            "timeout",
            "timed out",
            "rate",
            "429",
            "500",
            "502",
            "503",
            "504",
            "network",
            "connection",
            "watchdog_non_json",
            "watchdog_empty_summary",
        )
    )


def load_lab_focus_doc(path: Optional[Path], max_chars: int = 12000) -> str:
    if not path or not path.exists():
        return ""
    content = path.read_text(encoding="utf-8").strip()
    if len(content) > max_chars:
        content = content[:max_chars] + "\n...[TRUNCATED]..."
    return content


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_candidates_compact(jsonl_path: Path, max_candidates: Optional[int] = None) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for idx, line in enumerate(jsonl_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        cid = obj.get("candidate_id") or obj.get("candidateId") or f"cand_{idx:03d}"
        records.append(
            {
                "candidateId": str(cid),
                "title": obj.get("title", ""),
                "journal": obj.get("journal", ""),
                "pub_date": obj.get("pub_date", ""),
                "doi": obj.get("doi", ""),
                "url": obj.get("url", ""),
                "sources": obj.get("sources", []),
                "pmid": obj.get("pmid"),
                "pmcid": obj.get("pmcid"),
                "oa_fulltext_xml_url": obj.get("oa_fulltext_xml_url"),
                "paper_keywords": (obj.get("paper_keywords") or [])[:8],
                "matched_keywords": (obj.get("matched_keywords") or [])[:10],
                "score": obj.get("score", 0),
                "abstract": (obj.get("abstract") or "")[:1400],
            }
        )
        if max_candidates is not None and len(records) >= max_candidates:
            break
    return records


def bind_and_backfill_pitches(
    pitches: List[Dict[str, Any]],
    candidates: List[Dict[str, Any]],
    logger: logging.Logger,
) -> List[Dict[str, Any]]:
    """Bind every pitch to an original candidate, enforce uniqueness via stable internal key, and rebuild sourceApiRef."""
    by_cid = {str(c.get("candidateId", "")): c for c in candidates if c.get("candidateId")}
    by_stable_key: Dict[str, List[Dict[str, Any]]] = {}
    by_display_key: Dict[str, List[Dict[str, Any]]] = {}
    for c in candidates:
        sk = candidate_paper_key(c)
        by_stable_key.setdefault(sk, []).append(c)
        dk = paper_key(c.get("doi"), c.get("title"))
        by_display_key.setdefault(dk, []).append(c)

    seen_cids: Set[str] = set()
    seen_keys: Set[str] = set()
    bound: List[Dict[str, Any]] = []
    for p in pitches:
        if not isinstance(p, dict):
            continue
        cid = str(p.get("candidateId") or "").strip()
        ref = p.get("sourceApiRef") if isinstance(p.get("sourceApiRef"), dict) else {}
        orig = by_cid.get(cid)
        if not orig:
            # Fallback by key ONLY when the match is unambiguous (unique in candidate pool)
            pk = paper_key(ref.get("doi"), p.get("title"))
            matches = by_stable_key.get(pk) or by_display_key.get(pk) or []
            if len(matches) == 1:
                orig = matches[0]
            elif len(matches) > 1:
                logger.warning(
                    "[bind] Dropping pitch '%s': ambiguous title/DOI match (%d candidates); explicit candidateId required.",
                    p.get("pitchId"),
                    len(matches),
                )
                continue
        if not orig:
            logger.warning("[bind] Dropping unbound pitch '%s' (no matching candidate in pool).", p.get("pitchId"))
            continue
        orig_cid = str(orig["candidateId"])
        orig_key = candidate_paper_key(orig)
        if orig_cid in seen_cids or orig_key in seen_keys:
            logger.warning("[bind] Dropping duplicate nomination '%s' for already-selected candidate '%s'.", p.get("pitchId"), orig_cid)
            continue
        seen_cids.add(orig_cid)
        seen_keys.add(orig_key)

        p_fixed = dict(p)
        p_fixed["candidateId"] = orig_cid
        p_fixed["title"] = str(orig.get("title") or "")

        # Strictly rebuild sourceApiRef ONLY from authoritative harvested candidate record (never preserve model-fabricated DOI/URL)
        src_fixed: Dict[str, Any] = {}
        if orig.get("sources"):
            src_fixed["api"] = str(orig["sources"][0])
        if orig.get("journal"):
            src_fixed["journal"] = str(orig["journal"])
        if orig.get("doi"):
            src_fixed["doi"] = str(orig["doi"])
        if orig.get("url"):
            src_fixed["url"] = str(orig["url"])
        elif orig.get("doi"):
            src_fixed["url"] = f"https://doi.org/{orig['doi']}"
        if orig.get("pmid"):
            src_fixed["pmid"] = str(orig["pmid"])
        if orig.get("pmcid"):
            src_fixed["pmcid"] = str(orig["pmcid"])
        p_fixed["sourceApiRef"] = src_fixed
        bound.append(p_fixed)
    return bound


def extract_json_payload(raw_text: str) -> Any:
    text = raw_text.strip()
    m = FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("[")
        end = text.rfind("]")
        if start != -1 and end != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


class LLMClient:
    """Zero-dependency stateless LLM client supporting Gemini and OpenAI-compatible APIs."""

    def __init__(
        self,
        provider: str,
        model: str,
        api_key: str,
        base_url: Optional[str] = None,
        timeout_sec: int = 300,
        temperature: float = 0.2,
        thinking_level: Optional[str] = None,
        max_output_tokens: int = 8192,
    ) -> None:
        self.provider = provider.lower().strip()
        self.model = model.strip()
        self.api_key = api_key.strip()
        self.base_url = (base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        self.timeout_sec = timeout_sec
        self.temperature = temperature
        self.thinking_level = (thinking_level or "").strip().lower() or None
        self.max_output_tokens = int(os.environ.get("MAX_OUTPUT_TOKENS") or max_output_tokens)

    def generate(self, system_prompt: str, user_prompt: str, logger: logging.Logger, use_google_search: bool = False) -> str:
        if self.provider == "gemini":
            return self._call_gemini(system_prompt, user_prompt, logger, use_google_search=use_google_search)
        if self.provider in ("openai", "openai-compatible"):
            return self._call_openai(system_prompt, user_prompt, logger)
        raise ValueError(f"Unsupported LLM provider: {self.provider}")

    def _post_json(self, url: str, headers: Dict[str, str], payload: Dict[str, Any], logger: logging.Logger) -> Dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        last_err: Optional[Exception] = None
        for attempt in range(1, 4):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last_err = RuntimeError(f"HTTP {e.code} from {self.provider}")
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    wait = 2.0 * attempt
                    logger.warning("[%s] HTTP %d (attempt %d/3), retrying in %.1fs...", self.provider, e.code, attempt, wait)
                    time.sleep(wait)
                    continue
                raise last_err from None
            except Exception as e:
                last_err = e
                if attempt < 3:
                    wait = 2.0 * attempt
                    logger.warning("[%s] Request error (attempt %d/3): %s, retrying in %.1fs...", self.provider, attempt, type(e).__name__, wait)
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"{self.provider} request failed ({type(e).__name__})") from None
        raise last_err or RuntimeError("LLM call failed")

    def _call_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        logger: logging.Logger,
        use_google_search: bool = False,
    ) -> str:
        model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={urllib.parse.quote(self.api_key)}"
        gen_cfg: Dict[str, Any] = {
            "temperature": self.temperature,
            "maxOutputTokens": self.max_output_tokens,
        }
        if not use_google_search:
            gen_cfg["responseMimeType"] = "application/json"
        if self.thinking_level:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": self.thinking_level}
        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        }
        if use_google_search:
            payload["tools"] = [{"google_search": {}}]
        data = self._post_json(url, {"Content-Type": "application/json"}, payload, logger)
        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini returned no candidates")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))

    def _call_openai(self, system_prompt: str, user_prompt: str, logger: logging.Logger) -> str:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_output_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        model_name = self.model.rsplit("/", 1)[-1].lower()
        if model_name.startswith(("gpt-6", "gpt-5", "o1", "o3", "o4")):
            payload["max_completion_tokens"] = payload.pop("max_tokens")
            payload.pop("temperature", None)
        data = self._post_json(url, headers, payload, logger)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"OpenAI-compatible API returned no choices")
        return (choices[0].get("message") or {}).get("content") or ""


def build_client(
    role: str,
    cli_provider: Optional[str],
    cli_model: Optional[str],
    cli_thinking: Optional[str] = None,
) -> LLMClient:
    prefix = role.upper()
    provider = (
        cli_provider
        or os.environ.get(f"{prefix}_PROVIDER")
        or os.environ.get("LLM_PROVIDER")
        or ("gemini" if os.environ.get("GEMINI_API_KEY") else "openai")
    ).lower().strip()

    if provider == "gemini":
        api_key = os.environ.get(f"{prefix}_API_KEY") or os.environ.get("GEMINI_API_KEY") or ""
        role_default_model = (
            DEFAULT_GEMINI_SEARCHER_MODEL if prefix == "SEARCHER" else DEFAULT_GEMINI_AUDITOR_MODEL
        )
        model = (
            cli_model
            or os.environ.get(f"{prefix}_MODEL")
            or os.environ.get("LLM_MODEL")
            or role_default_model
        )
        base_url = None
    else:
        api_key = os.environ.get(f"{prefix}_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
        model = (
            cli_model
            or os.environ.get(f"{prefix}_MODEL")
            or os.environ.get("LLM_MODEL")
            or DEFAULT_OPENAI_MODEL
        )
        base_url = os.environ.get(f"{prefix}_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_BASE_URL

    if not api_key:
        raise RuntimeError(
            f"Missing API key for {role} (provider='{provider}'). "
            f"Set {prefix}_API_KEY or {'GEMINI_API_KEY' if provider == 'gemini' else 'OPENAI_API_KEY'}."
        )
    thinking_level = (
        cli_thinking
        or os.environ.get(f"{prefix}_THINKING_LEVEL")
        or os.environ.get("LLM_THINKING_LEVEL")
        or ""
    ).strip().lower() or None
    return LLMClient(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        thinking_level=thinking_level,
    )


def check_private_output(raw, stage):
    """Block literal echoes before saving a response or feeding a retry."""
    names = ("SEARCHER_SYSTEM_PROMPT", "AUDITOR_SYSTEM_PROMPT",
             "DEFENSIVE_DIRECTIVE_SECRET",
             "LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET",
             "DIGEST_LAB_FOCUS", "WATCHDOG_SYSTEM_PROMPT")
    phrases = [os.getenv(k, "") for k in names]
    if os.getenv("DIGEST_STAGE_PROMPTS"):
        phrases.extend(json.loads(os.environ["DIGEST_STAGE_PROMPTS"]).values())
    canary = os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN") or os.getenv("CANARY_TOKEN") or ""
    safe, reason = sg.check_canary_and_prompt_leak(raw, canary, phrases)
    if not safe:
        raise RuntimeError(f"{stage} response blocked ({reason})")


def run_validated_stage(
    stage_name: str,
    client: LLMClient,
    system_prompt: str,
    user_prompt: str,
    validator: Callable[[Any], List[str]],
    max_retries: int,
    logger: logging.Logger,
    use_google_search: bool = False,
) -> Any:
    current_prompt = user_prompt
    error_history: List[str] = []
    for attempt in range(1, max_retries + 2):
        logger.info(
            "[%s] Calling %s (%s, google_search=%s) attempt %d/%d...",
            stage_name, client.provider, client.model, use_google_search, attempt, max_retries + 1,
        )
        raw = client.generate(system_prompt, current_prompt, logger, use_google_search=use_google_search)
        check_private_output(raw, stage_name)
        try:
            parsed = extract_json_payload(raw)
        except Exception as e:
            errors = [f"Output was not valid JSON array: {e}"]
            parsed = None
        else:
            check_private_output(json.dumps(parsed, ensure_ascii=False), stage_name)
            errors = validator(parsed)

        if not errors:
            logger.info("[%s] PASS validation (%d item(s)).", stage_name, len(parsed) if isinstance(parsed, list) else 1)
            return parsed

        logger.warning("[%s] Validation failed (%d errors)", stage_name, len(errors))
        if attempt > max_retries:
            raise RuntimeError(f"Stage '{stage_name}' failed validation after {max_retries + 1} attempts")

        error_history.append(f"Attempt {attempt}: " + "; ".join(errors[:8]))
        err_block = "\n".join(f"- {e}" for e in errors)
        hist_block = (
            "\n\nEARLIER ATTEMPT ERRORS (DO NOT RE-INTRODUCE):\n"
            + "\n".join(f"- {h}" for h in error_history[:-1])
            if len(error_history) > 1
            else ""
        )
        current_prompt = (
            f"{user_prompt}\n\n"
            f"PREVIOUS OUTPUT FAILED DETERMINISTIC VALIDATION:\n{err_block}"
            f"{hist_block}\n\n"
            f"Previous invalid output (fix ALL errors above and return ONLY the corrected valid JSON array):\n{raw[:6000]}"
        )
    raise RuntimeError(f"Stage '{stage_name}' exhausted retries.")


def _norm_title_for_match(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _titles_match_strict(a: str, b: str) -> bool:
    import difflib
    na, nb = _norm_title_for_match(a), _norm_title_for_match(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = set(na.split()), set(nb.split())
    if not ta or not tb:
        return False
    jaccard = len(ta & tb) / len(ta | tb)
    seq_ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    return jaccard >= 0.85 and seq_ratio >= 0.88


def _epmc_lookup_oa_xml(query: str, expected_title: str = "", timeout: int = 15) -> Optional[Tuple[str, str, str]]:
    """Query Europe PMC REST API for an OA/preprint fullTextXML URL."""
    params = urllib.parse.urlencode({
        "query": query,
        "format": "json",
        "resultType": "core",
        "pageSize": "5",
    })
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?{params}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "LabWeeklyDigest/1.0 (EuropePMC Methods Fallback)"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    results = (data.get("resultList") or {}).get("result") or []
    for item in results:
        if expected_title and not _titles_match_strict(expected_title, item.get("title") or ""):
            continue
        pmcid = (item.get("pmcid") or "").strip()
        src = (item.get("source") or "").strip().upper()
        item_id = (item.get("id") or "").strip()
        is_oa = str(item.get("isOpenAccess") or "").upper() == "Y"
        matched_doi = (item.get("doi") or "").strip()
        if pmcid and is_oa:
            return (
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML",
                "Preprint/OA Fallback (PMC)" if expected_title else "Peer-Reviewed OA XML (PMC)",
                matched_doi,
            )
        if src == "PPR" and item_id:
            return (
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{item_id}/fullTextXML",
                "Preprint Fallback (EuropePMC PPR — unreviewed preprint)",
                matched_doi,
            )
    return None


def enrich_methods_for_pitches(
    pitches: List[Dict[str, Any]],
    candidates: List[Dict[str, Any]],
    max_words: int,
    logger: logging.Logger,
) -> Dict[str, str]:
    if fm is None:
        return {}
    doi_map = {(c.get("doi") or "").lower(): c for c in candidates if c.get("doi")}
    excerpts: Dict[str, str] = {}
    for p in pitches:
        pid = p.get("pitchId", "")
        ref = p.get("sourceApiRef") or {}
        doi = (ref.get("doi") or "").lower()
        title = (p.get("title") or "").strip()
        cand = doi_map.get(doi) or {}
        if not title:
            title = (cand.get("title") or "").strip()

        xml_candidates: List[Tuple[str, str, str]] = []
        xml_url = cand.get("oa_fulltext_xml_url")
        pmcid = cand.get("pmcid")
        if not xml_url and pmcid:
            xml_url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
        if xml_url:
            xml_candidates.append((xml_url, "Peer-Reviewed/Candidate OA XML", doi))
        elif doi:
            try:
                hit = _epmc_lookup_oa_xml(f'DOI:"{doi}"', expected_title="")
                if hit:
                    xml_candidates.append(hit)
            except Exception as e:
                logger.info("[methods] EPMC DOI lookup skipped for %s (%s): %s", pid, doi, e)

        if not xml_candidates and title:
            safe_title = re.sub(r'["\\]', " ", title).strip()
            if len(safe_title) >= 15:
                try:
                    hit = _epmc_lookup_oa_xml(
                        f'TITLE:"{safe_title}" AND (SRC:PPR OR OPEN_ACCESS:Y)',
                        expected_title=title,
                    )
                    if hit:
                        xml_candidates.append(hit)
                except Exception as e:
                    logger.info("[methods] EPMC preprint fallback skipped for %s (%s): %s", pid, doi, e)

        for cand_url, source_label, matched_doi in xml_candidates:
            try:
                xml_bytes = fm.fetch_xml(cand_url, timeout=20)
                excerpt = fm.extract_methods_from_xml(xml_bytes, max_words=max_words)
                if excerpt and len(excerpt.split()) >= 30:
                    m_flt = sg.IngressSecurityFilter(max_chars=4000, require_biotech_domain=False, enable_dedup=False)
                    m_res = m_flt.process(excerpt, source_url=cand_url)
                    if m_res.accepted:
                        provenance = f"[SOURCE: {source_label} | DOI: {matched_doi or doi or 'N/A'} | URL: {cand_url}]\n"
                        excerpts[pid] = provenance + m_res.cleaned_text
                        logger.info(
                            "[methods] Enriched %s (%s) with %d words via %s (L1 sanitized).",
                            pid, doi, len(m_res.cleaned_text.split()), source_label,
                        )
                        break
            except Exception as e:
                logger.info("[methods] Skipped OA XML (%s) for %s (%s): %s", source_label, pid, doi, e)
    return excerpts


STAGES = ("pitch", "critique", "rebuttal", "verdict")


def load_private_prompts():
    """Validate all four stages before the first live request."""
    searcher = sg.load_secret_or_file("SEARCHER_SYSTEM_PROMPT", required=True)
    auditor = sg.load_secret_or_file("AUDITOR_SYSTEM_PROMPT", required=True)
    sg.build_defensive_system_prompt(searcher, role="searcher")
    raw = sg.load_secret_or_file("DIGEST_STAGE_PROMPTS", required=True)
    try:
        stages = json.loads(raw)
    except ValueError:
        raise RuntimeError("Invalid JSON in DIGEST_STAGE_PROMPTS") from None
    if not isinstance(stages, dict) or any(
        not isinstance(stages.get(k), str) or not stages[k].strip() for k in STAGES
    ):
        raise RuntimeError("DIGEST_STAGE_PROMPTS requires nonempty pitch, critique, rebuttal and verdict strings")
    return searcher, auditor, stages


def stage_input(stage, instructions, wrapped, focus="", **limits):
    header = "Candidate Pool JSON (UNTRUSTED DATA)" if stage == "pitch" else "UNTRUSTED INPUT DATA"
    fields = [f"Stage: {stage}", instructions[stage], json.dumps(limits)]
    if focus:
        fields.append("Lab focus:\n" + focus)
    return "\n\n".join(fields + [header + ":\n" + wrapped])


def build_mock_digest_data() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Generate deterministic mock 01..04 JSON data to test validation, MD/HTML rendering, and publishing with 0 LLM tokens."""
    pitches = [
        {
            "pitchId": "mock_01",
            "title": "[MOCK] High-Fidelity Cas9 Trans-Nuclease SNV Detection Assay",
            "sourceApiRef": {"api": "crossref", "journal": "Nature Methods", "doi": "10.1000/mock.smith.01", "url": "https://doi.org/10.1000/mock.smith.01"},
            "category": "methods_tool",
            "labRelevance": "Directly applicable to our nucleic-acid diagnostics and high-specificity Cas9 assay workflows.",
            "keyTakeaways": ["Mismatch at -14 upstream of NGG PAM suppresses trans-cleavage", "Uses 18 nt truncated crRNA + Cas9 R691A"],
            "significance": "Enables single-nucleotide discrimination without custom chemically modified probes.",
            "summary": "Mock paper generated in --mock-agents mode (0 LLM tokens) to verify downstream schema validation, Markdown/HTML weekly report rendering, and GitHub Actions publishing.",
        },
        {
            "pitchId": "mock_02",
            "title": "[MOCK] Custom Non-Commercial Sugar-Modified Oligo Synthesis",
            "sourceApiRef": {"api": "pubmed", "journal": "bioRxiv", "doi": "10.1000/mock.oligo.02", "url": "https://doi.org/10.1000/mock.oligo.02"},
            "category": "adjacent_field",
            "labRelevance": "Interesting chemistry, though not immediately adoptable without commercial phosphoramidites.",
            "keyTakeaways": ["3'-terminal sugar modification improves exonuclease resistance"],
            "significance": "Potential future reagent if commercialized.",
            "summary": "Mock lower-priority paper generated in --mock-agents mode to verify multi-status badges and filtering in digest.html.",
        },
    ]
    critiques = [
        {
            "pitchId": "mock_01",
            "preliminaryScore": 3,
            "questions": [{"id": "Q1", "question": "Does the -14 checkpoint hold for wobble rG:dT pairs?"}],
            "comment": "Promising method; needs clarity on wobble-pair specificity.",
        },
        {
            "pitchId": "mock_02",
            "preliminaryScore": 2,
            "questions": [{"id": "Q1", "question": "Are the modified phosphoramidites commercially available?"}],
            "comment": "Requires custom organic synthesis not standard in most biology labs.",
        },
    ]
    rebuttals = [
        {
            "pitchId": "mock_01",
            "answers": [{"id": "Q1", "response": "Noted in limitations; authors recommend avoiding rG:dT wobble positions or adding a secondary mismatch.", "evidenceUrl": "https://doi.org/10.1000/mock.smith.01"}],
            "summary": "Well-characterized limitation with practical guide-design workaround.",
        },
        {
            "pitchId": "mock_02",
            "answers": [{"id": "Q1", "response": "Not yet commercially available; requires 6-step in-house synthesis.", "evidenceUrl": "https://doi.org/10.1000/mock.oligo.02"}],
            "summary": "Low immediate actionability for standard wet labs.",
        },
    ]
    verdicts = [
        {
            "pitchId": "mock_01",
            "finalScore": 4,
            "venueConfidence": 5,
            "rubric": {"novelty": 4, "rigor": 5, "labRelevance": 5, "actionability": 4},
            "decision": "must_read",
            "rationale": "Raised from 3 to 4: strong peer-reviewed method with clear guide-design rules for journal club discussion.",
        },
        {
            "pitchId": "mock_02",
            "finalScore": 2,
            "venueConfidence": 2,
            "rubric": {"novelty": 3, "rigor": 3, "labRelevance": 2, "actionability": 1},
            "decision": "skip",
            "rationale": "Held at 2: custom synthesis barrier makes this low-priority for routine lab adoption.",
        },
    ]
    return pitches, critiques, rebuttals, verdicts


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Orchestrator")
    parser.add_argument("--candidates", required=True, help="Path to candidates/latest.jsonl")
    parser.add_argument(
        "--lab-focus",
        default=None,
        help="Optional local profile outside the repository. DIGEST_LAB_FOCUS takes precedence.",
    )
    parser.add_argument("--output-dir", required=False, help="Directory to write 01..04 JSONs, digest.md, digest.html, and report_meta.json")
    parser.add_argument("--state-file", help="Optional path to last_digested_sha256.txt for idempotency")
    parser.add_argument("--reviewed-db", help="Path to reviewed_papers.json tracking previously reviewed papers")
    parser.add_argument("--pending-queue", help="Optional path to pending_queue.json preserving unreviewed backlog across batches")
    parser.add_argument("--quarantined-db", help="Optional path to quarantined_papers.json isolating permanently rejected candidates")
    parser.add_argument("--enqueue-only", action="store_true", help="Only merge new candidates into pending_queue.json and exit (0 LLM tokens)")
    parser.add_argument("--force", action="store_true", help="Run even if candidates SHA-256 matches state-file")
    parser.add_argument("--mock-agents", action="store_true", help="Skip LLM API calls (0 tokens) and run validation + MD/HTML rendering with mock data")
    parser.add_argument("--max-candidates", type=int, default=int(os.environ.get("MAX_CANDIDATES") or 100), help="Max candidates fed to Searcher (default 100)")
    parser.add_argument("--max-pitches", type=int, default=int(os.environ.get("MAX_PITCHES") or 20), help="Max papers selected by Searcher (default 20)")
    parser.add_argument("--max-must-read", "--max-shortlist", dest="max_must_read", type=int, default=int(os.environ.get("MAX_MUST_READ") or 5), help="Max must_read papers (default 5)")
    parser.add_argument("--max-retries", type=int, default=2, help="Max repair retries per stage on validation failure")
    parser.add_argument("--fetch-methods", action="store_true", default=True, help="Fetch OA XML Methods excerpts for selected papers")
    parser.add_argument("--no-fetch-methods", dest="fetch_methods", action="store_false")
    parser.add_argument("--searcher-provider", help="Override Searcher provider (gemini|openai)")
    parser.add_argument("--searcher-model", help="Override Searcher model name")
    parser.add_argument("--auditor-provider", help="Override Auditor provider (gemini|openai)")
    parser.add_argument("--auditor-model", help="Override Auditor model name")
    parser.add_argument("--searcher-thinking", help="Thinking level for Searcher (e.g. low|medium|high)")
    parser.add_argument("--auditor-thinking", help="Thinking level for Auditor (e.g. low|medium|high)")
    parser.add_argument(
        "--google-search",
        choices=["off", "proxy", "rebuttal", "all"],
        default=os.environ.get("GOOGLE_SEARCH_MODE", "proxy").strip().lower() or "proxy",
        help="Rebuttal evidence mode: proxy (default, Tier-1 EuropePMC proxy) | off | rebuttal (Gemini search) | all",
    )
    parser.add_argument("--log-file", help="Optional log file path")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--identity-links", help="Optional DOI/PMID observations from this harvest")
    args = parser.parse_args(argv)
    if args.max_candidates < 1 or args.max_pitches < 1 or args.max_must_read < 0 or args.max_retries < 0:
        parser.error("Candidate and pitch limits must be positive; must-read and retry limits must be non-negative")
    if args.enqueue_only and not (args.pending_queue or args.reviewed_db):
        parser.error("--enqueue-only requires --pending-queue or --reviewed-db")
    if not args.enqueue_only and not args.output_dir:
        parser.error("--output-dir is required unless --enqueue-only is set")

    logger = setup_logger(Path(args.log_file) if args.log_file else None, args.log_level)
    cand_path = Path(args.candidates)
    if not cand_path.exists():
        logger.error("Candidates file not found: %s", cand_path)
        return 2

    cand_hash = sha256_file(cand_path)
    state_path = Path(args.state_file) if args.state_file else None
    reviewed_path = Path(args.reviewed_db) if args.reviewed_db else None
    pending_path = (
        Path(args.pending_queue)
        if args.pending_queue
        else (reviewed_path.parent / "pending_queue.json" if reviewed_path else None)
    )
    quarantined_path = (
        Path(args.quarantined_db)
        if args.quarantined_db
        else (
            pending_path.parent / "quarantined_papers.json"
            if pending_path
            else (reviewed_path.parent / "quarantined_papers.json" if reviewed_path else None)
        )
    )

    reviewed_db = load_reviewed_db(reviewed_path)
    pending_queue = load_pending_queue(pending_path)
    quarantined_db = load_quarantined_db(quarantined_path)

    if (not args.enqueue_only and state_path and state_path.exists() and not args.force
            and not args.mock_agents and not pending_queue and not args.identity_links):
        if state_path.read_text(encoding="utf-8").strip() == cand_hash:
            logger.info("SKIP: candidates/latest.jsonl unchanged and pending queue empty.")
            return 0

    batch_candidates = load_candidates_compact(cand_path, max_candidates=None)
    if args.mock_agents and not args.enqueue_only:
        unreviewed_candidates = batch_candidates
    else:
        links = json.loads(Path(args.identity_links).read_text(encoding="utf-8")) if args.identity_links else []
        if not isinstance(links, list) or not all(isinstance(x, dict) for x in links):
            raise ValueError("Invalid identity link observations")
        before = json.dumps([reviewed_db, quarantined_db], ensure_ascii=False)
        reconcile_batch(batch_candidates, pending_queue, reviewed_db, quarantined_db, links,
                        force=args.force and not args.enqueue_only)
        if before != json.dumps([reviewed_db, quarantined_db], ensure_ascii=False):
            if reviewed_db:
                save_reviewed_db(reviewed_path, reviewed_db)
            if quarantined_db:
                save_quarantined_db(quarantined_path, quarantined_db)

        def eligible(key):
            return key not in quarantined_db and (
                (args.force and not args.enqueue_only) or not reviewed_db.get(key, {}).get("reviewed")
            )

        pending_queue = {k: dict(v, _paper_key=k) for k, v in pending_queue.items() if eligible(k)}
        original_count = len(pending_queue)
        for row in batch_candidates:
            key = candidate_paper_key(row)
            if eligible(key) and key not in pending_queue:
                pending_queue[key] = dict(row, _paper_key=key)
        save_pending_queue(pending_path, pending_queue)
        if args.enqueue_only:
            logger.info("ENQUEUE-ONLY: added %d, total %d.", len(pending_queue)-original_count, len(pending_queue))
            return 0
        unreviewed_candidates = [
            dict(rec, candidateId=f"cand_{idx:03d}") for idx, rec in enumerate(pending_queue.values(), 1)
        ]

    skipped_cnt = max(0, len(batch_candidates) - len(unreviewed_candidates))
    if skipped_cnt > 0:
        logger.info("Filtered out %d already-reviewed/quarantined candidate(s).", skipped_cnt)
    if not unreviewed_candidates:
        logger.info("SKIP: no eligible candidates left. 0 LLM tokens spent.")
        return 0
    has_remaining_candidates = len(unreviewed_candidates) > args.max_candidates
    candidates = unreviewed_candidates[:args.max_candidates]

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    focus_path = Path(args.lab_focus) if args.lab_focus else None
    lab_focus_md = os.getenv("DIGEST_LAB_FOCUS", "").strip() or load_lab_focus_doc(focus_path)
    if lab_focus_md:
        logger.info("Loaded lab focus profile")
    else:
        logger.info("No lab focus profile found at %s (running with general academic screening).", focus_path)

    if args.mock_agents:
        logger.info("[mock-agents] Skipping LLM API calls (0 tokens); validating mock 01..04 JSONs...")
        pitches, critiques, rebuttals, verdicts = build_mock_digest_data()
        canary_token = (os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN") or os.getenv("CANARY_TOKEN") or "").strip()
        mock_allowed_urls = [
            ((p.get("sourceApiRef") or {}).get("url") or "") for p in pitches if isinstance(p, dict)
        ]
        for stage, errs in (
            ("pitch", sg.make_hardened_validator("pitch", max_pitches=args.max_pitches, canary_token=canary_token)(pitches)),
            ("critique", sg.make_hardened_validator("critique", pitches=pitches, canary_token=canary_token)(critiques)),
            ("rebuttal", sg.make_hardened_validator("rebuttal", critiques=critiques, allowed_evidence_urls=mock_allowed_urls, canary_token=canary_token)(rebuttals)),
            ("verdict", sg.make_hardened_validator("verdict", critiques=critiques, max_shortlist=args.max_must_read, canary_token=canary_token)(verdicts)),
        ):
            if errs:
                raise RuntimeError(f"Mock {stage} failed validation: {errs}")
        (out_dir / "01_pitches.json").write_text(json.dumps(pitches, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "02_critiques.json").write_text(json.dumps(critiques, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "03_rebuttals.json").write_text(json.dumps(rebuttals, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "04_verdict.json").write_text(json.dumps(verdicts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        searcher_base_sys, auditor_base_sys, stages = load_private_prompts()
        searcher = build_client("searcher", args.searcher_provider, args.searcher_model, args.searcher_thinking)
        auditor = build_client("auditor", args.auditor_provider, args.auditor_model, args.auditor_thinking)
        canary_token = (os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN") or os.getenv("CANARY_TOKEN") or "").strip()
        # L1 + optional L2 Watchdog screening across the full eligible queue until max_candidates
        # valid papers are collected (prevents head-of-line blocking). Permanent rejections are
        # quarantined; transient Watchdog errors are deferred to the back of pending_queue.
        ingress_flt = sg.IngressSecurityFilter(max_chars=4000, max_per_domain_per_day=500, require_biotech_domain=False, enable_dedup=False)
        watchdog = sg.WatchdogClient(canary_token=canary_token, logger=logger)
        sanitized_candidates: List[Dict[str, Any]] = []
        deferred_keys: List[str] = []
        quarantined_any = False
        today_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        max_transient_retries = 3

        for c in unreviewed_candidates:
            if len(sanitized_candidates) >= args.max_candidates:
                break
            k = candidate_paper_key(c)
            raw_blob = f"{c.get('title', '')}\n{c.get('abstract', '')}".strip()
            res = ingress_flt.process(raw_blob, source_url=c.get("url") or "")
            if not res.accepted:
                reason = getattr(res, "drop_reason", "") or getattr(res, "reject_reason", "") or getattr(res, "reason", "") or "l1_ingress_rejected"
                quarantined_db[k] = {
                    "title": c.get("title", ""),
                    "doi": c.get("doi", ""),
                    "pmid": c.get("pmid"),
                    "reason": str(reason),
                    "quarantined_date": today_utc,
                }
                pending_queue.pop(k, None)
                quarantined_any = True
                logger.warning("Quarantined permanently rejected candidate %s (%s).", k, reason)
                continue
            c_clean = dict(c)
            c_clean["title"] = sg.strip_llm_control_tokens_gate4(sg.sanitize_text_gate3(str(c.get("title", "")))[0])[0][:300]
            if watchdog.is_active:
                ok_w, w_sum, w_reason = watchdog.rewrite_single(res.cleaned_text)
                if not ok_w:
                    if is_transient_gate_failure(w_reason):
                        rec = pending_queue.get(k, dict(c))
                        retries = int(rec.get("_transient_retries") or 0) + 1
                        if retries >= max_transient_retries:
                            quarantined_db[k] = {
                                "title": c.get("title", ""),
                                "doi": c.get("doi", ""),
                                "pmid": c.get("pmid"),
                                "reason": f"watchdog_max_retries_exceeded:{w_reason}",
                                "quarantined_date": today_utc,
                            }
                            pending_queue.pop(k, None)
                            quarantined_any = True
                            logger.warning("Quarantined candidate %s after %d transient Watchdog failures.", k, retries)
                        else:
                            rec["_transient_retries"] = retries
                            rec["_last_error"] = str(w_reason)
                            pending_queue[k] = rec
                            deferred_keys.append(k)
                            logger.warning("Deferred candidate %s to back of queue (transient Watchdog error #%d: %s).", k, retries, w_reason)
                    else:
                        quarantined_db[k] = {
                            "title": c.get("title", ""),
                            "doi": c.get("doi", ""),
                            "pmid": c.get("pmid"),
                            "reason": str(w_reason or "watchdog_rejected"),
                            "quarantined_date": today_utc,
                        }
                        pending_queue.pop(k, None)
                        quarantined_any = True
                        logger.warning("Quarantined Watchdog-blocked candidate %s (%s).", k, w_reason)
                    continue
                c_clean["abstract"] = w_sum
                c_clean["abstractSourceType"] = "watchdog_rewritten"
            else:
                c_clean["abstract"] = res.cleaned_text
                c_clean["abstractSourceType"] = "sanitized_primary"
            sanitized_candidates.append(c_clean)

        # Move transiently deferred items to the back of pending_queue so healthy items go first next run
        for dk in deferred_keys:
            if dk in pending_queue:
                rec = pending_queue.pop(dk)
                pending_queue[dk] = rec

        if quarantined_any and quarantined_path:
            save_quarantined_db(quarantined_path, quarantined_db)
        if (quarantined_any or deferred_keys) and pending_path:
            save_pending_queue(pending_path, pending_queue)

        candidates = sanitized_candidates
        processed_key_set = {candidate_paper_key(c) for c in candidates}
        has_remaining_candidates = any(k not in processed_key_set for k in pending_queue.keys())
        if not candidates:
            logger.info("SKIP: no eligible candidates passed L1/L2 security gates.")
            return 0

        # Step 1: Searcher Pitch (wrap ONLY untrusted candidate JSON inside <EXT_...>)
        llm_candidates = [{fk: fv for fk, fv in c.items() if not str(fk).startswith("_")} for c in candidates]
        cand_wrapped, step1_tag = sg.wrap_untrusted_text(json.dumps(llm_candidates, ensure_ascii=False))
        step1_prompt = stage_input("pitch", stages, cand_wrapped, lab_focus_md, max_pitches=args.max_pitches)
        pitches = run_validated_stage(
            "pitch",
            searcher,
            sg.build_defensive_system_prompt(searcher_base_sys, role="searcher", canary_token=canary_token, delimiter_tag=step1_tag),
            step1_prompt,
            sg.make_hardened_validator("pitch", max_pitches=args.max_pitches, canary_token=canary_token),
            args.max_retries,
            logger,
            use_google_search=(args.google_search == "all"),
        )
        pitches = bind_and_backfill_pitches(pitches, candidates, logger)
        if not pitches:
            raise RuntimeError("Stage 'pitch' produced no pitches matching valid candidateIds from the candidate pool.")
        (out_dir / "01_pitches.json").write_text(json.dumps(pitches, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # Optional OA Methods enrichment (0 LLM tokens + L1 sanitized)
        methods_excerpts = (
            enrich_methods_for_pitches(pitches, candidates, max_words=800, logger=logger) if args.fetch_methods else {}
        )

        # Build provenance-tagged abstract map strictly keyed by pitchId (for Step 2 & Step 3)
        cand_by_cid = {str(c.get("candidateId", "")): c for c in candidates if c.get("candidateId")}
        pitch_abstracts: Dict[str, Dict[str, str]] = {}
        has_watchdog_rewrites = False
        for p_item in pitches:
            pid = p_item.get("pitchId", "")
            orig_c = cand_by_cid.get(str(p_item.get("candidateId", "")))
            if pid and orig_c and orig_c.get("abstract"):
                src_type = str(orig_c.get("abstractSourceType") or "sanitized_primary")
                if src_type == "watchdog_rewritten":
                    has_watchdog_rewrites = True
                pitch_abstracts[pid] = {
                    "sourceType": src_type,
                    "text": str(orig_c["abstract"]),
                }
        if has_watchdog_rewrites:
            abstracts_header = (
                "PAPER ABSTRACTS (by pitchId, provenance-tagged: sanitized_primary vs watchdog_rewritten "
                "— watchdog_rewritten entries are LLM-rewritten safety summaries, NOT verbatim original abstracts):"
            )
        else:
            abstracts_header = "ORIGINAL PAPER ABSTRACTS (by pitchId, sanitized_primary):"

        # Step 2: Independent Auditor Critique (wrap ONLY untrusted pitches + provenance-tagged abstracts)
        step2_data_blob = f"01_pitches.json:\n{json.dumps(pitches, ensure_ascii=False)}"
        if pitch_abstracts:
            step2_data_blob += f"\n\n{abstracts_header}\n{json.dumps(pitch_abstracts, ensure_ascii=False)}"
        pitches_wrapped, step2_tag = sg.wrap_untrusted_text(step2_data_blob)
        step2_wrapped = stage_input("critique", stages, pitches_wrapped, lab_focus_md)
        critiques = run_validated_stage(
            "critique",
            auditor,
            sg.build_defensive_system_prompt(auditor_base_sys, role="auditor", canary_token=canary_token, delimiter_tag=step2_tag),
            step2_wrapped,
            sg.make_hardened_validator("critique", pitches=pitches, canary_token=canary_token),
            args.max_retries,
            logger,
            use_google_search=(args.google_search == "all"),
        )
        (out_dir / "02_critiques.json").write_text(json.dumps(critiques, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if watchdog.is_active and methods_excerpts:
            clean_methods: Dict[str, str] = {}
            for pid, txt in methods_excerpts.items():
                ok_w, w_sum, _ = watchdog.rewrite_single(txt)
                if ok_w:
                    clean_methods[pid] = w_sum
            methods_excerpts = clean_methods

        # Optional L3 Rebuttal One-Way Search Proxy
        allowed_evidence_urls: Optional[Set[str]] = None
        proxy_cards_block = ""
        if args.google_search == "proxy":
            allowed_evidence_urls = set()
            for p_item in pitches:
                ref = p_item.get("sourceApiRef") or {}
                if ref.get("url"):
                    allowed_evidence_urls.add(str(ref["url"]))
                if ref.get("doi"):
                    allowed_evidence_urls.add(f"https://doi.org/{ref['doi']}")
            proxy = sg.RebuttalSearchProxy(watchdog=watchdog, logger=logger)
            all_cards: List[Dict[str, str]] = []
            for c_item in critiques:
                qs = [str(q.get("question", ""))[:100] for q in (c_item.get("questions") or [])[:2] if isinstance(q, dict)]
                clean_qs = [re.sub(r"[^A-Za-z0-9\s\-']", " ", q).strip()[:120] for q in qs if q.strip()]
                if not clean_qs:
                    continue
                cards, fetched_urls, _ = proxy.fetch_evidence_cards(clean_qs[:2])
                allowed_evidence_urls.update(fetched_urls)
                all_cards.extend(cards)
            if all_cards:
                proxy_cards_block = (
                    "\n\nVERIFIED TIER-1 EVIDENCE CARDS:\n"
                    + json.dumps(all_cards, ensure_ascii=False, indent=2)
                )

        # Step 3: Searcher 1-Round Evidence Check / Rebuttal (wrap ONLY untrusted external payloads)
        methods_header = (
            "OA Methods Excerpts (by pitchId, watchdog_rewritten):"
            if watchdog.is_active
            else "OA Methods Excerpts (by pitchId, sanitized_primary):"
        )
        step3_data_blob = (
            f"01_pitches.json:\n{json.dumps(pitches, ensure_ascii=False)}\n\n"
            f"02_critiques.json:\n{json.dumps(critiques, ensure_ascii=False)}"
            + (f"\n\n{abstracts_header}\n{json.dumps(pitch_abstracts, ensure_ascii=False)}" if pitch_abstracts else "")
            + (f"\n\n{methods_header}\n{json.dumps(methods_excerpts, ensure_ascii=False)}" if methods_excerpts else "")
            + proxy_cards_block
        )
        step3_data_wrapped, step3_tag = sg.wrap_untrusted_text(step3_data_blob)
        step3_wrapped = stage_input("rebuttal", stages, step3_data_wrapped, lab_focus_md)
        rebuttals = run_validated_stage(
            "rebuttal",
            searcher,
            sg.build_defensive_system_prompt(searcher_base_sys, role="searcher", canary_token=canary_token, delimiter_tag=step3_tag),
            step3_wrapped,
            sg.make_hardened_validator(
                "rebuttal",
                critiques=critiques,
                allowed_evidence_urls=allowed_evidence_urls,
                canary_token=canary_token,
            ),
            args.max_retries,
            logger,
            use_google_search=(args.google_search in ("rebuttal", "all")),
        )
        (out_dir / "03_rebuttals.json").write_text(json.dumps(rebuttals, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # Step 4: Auditor Final Verdict (wrap ONLY untrusted JSON payloads; include evidence excerpts for cross-checking)
        step4_data_blob = (
            f"01_pitches.json:\n{json.dumps(pitches, ensure_ascii=False)}\n\n"
            f"02_critiques.json:\n{json.dumps(critiques, ensure_ascii=False)}\n\n"
            f"03_rebuttals.json:\n{json.dumps(rebuttals, ensure_ascii=False)}"
            + (f"\n\n{methods_header}\n{json.dumps(methods_excerpts, ensure_ascii=False)}" if methods_excerpts else "")
            + proxy_cards_block
        )
        step4_data_wrapped, step4_tag = sg.wrap_untrusted_text(step4_data_blob)
        step4_wrapped = stage_input("verdict", stages, step4_data_wrapped, lab_focus_md, max_must_read=args.max_must_read)
        verdicts = run_validated_stage(
            "verdict",
            auditor,
            sg.build_defensive_system_prompt(auditor_base_sys, role="auditor", canary_token=canary_token, delimiter_tag=step4_tag),
            step4_wrapped,
            sg.make_hardened_validator("verdict", critiques=critiques, max_shortlist=args.max_must_read, canary_token=canary_token),
            args.max_retries,
            logger,
            use_google_search=(args.google_search == "all"),
        )
        (out_dir / "04_verdict.json").write_text(json.dumps(verdicts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Step 5: Deterministic Digest Rendering (0 LLM tokens)
    digest_md = vd.render_digest(out_dir)
    (out_dir / "digest.md").write_text(digest_md, encoding="utf-8")
    digest_html = vd.render_digest_html(out_dir)
    (out_dir / "digest.html").write_text(digest_html, encoding="utf-8")
    logger.info("Rendered weekly digest -> %s & %s", out_dir / "digest.md", out_dir / "digest.html")

    # Compute deterministic logical report_id from actual processed paper keys (independent of UTC date)
    if args.mock_agents:
        processed_keys = sorted({
            paper_key((p.get("sourceApiRef") or {}).get("doi"), p.get("title")) for p in pitches
        }) or ["mock"]
    else:
        processed_keys = sorted({candidate_paper_key(c) for c in candidates})
    report_id = compute_report_id(processed_keys)
    report_meta = {
        "report_id": report_id,
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_batch_hash": cand_hash,
        "processed_paper_keys": processed_keys,
        "candidate_count": len(candidates),
        "pitch_count": len(pitches),
        "must_read_count": sum(1 for v in verdicts if v.get("decision") == "must_read"),
    }
    (out_dir / "report_meta.json").write_text(json.dumps(report_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not args.mock_agents:
        if reviewed_path:
            today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            verdict_by_pid = {v["pitchId"]: v for v in verdicts}
            pitch_by_cid = {str(p.get("candidateId", "")): p for p in pitches if p.get("candidateId")}
            for c in candidates:
                k = candidate_paper_key(c)
                cid = str(c.get("candidateId", ""))
                entry = dict(reviewed_db.get(k, {}))
                if entry.get("reviewed") and entry.get("decision"):
                    prev_snap = {
                        "reviewed_date": entry.get("reviewed_date"),
                        "decision": entry.get("decision"),
                    }
                    if "score" in entry:
                        prev_snap["score"] = entry["score"]
                    if "pitchId" in entry:
                        prev_snap["pitchId"] = entry["pitchId"]
                    hist = list(entry.get("history") or [])
                    hist.append(prev_snap)
                    entry["history"] = hist[-10:]
                entry.update({
                    "title": c.get("title", entry.get("title", "")),
                    "doi": c.get("doi") or entry.get("doi", ""),
                    "pmid": c.get("pmid") or entry.get("pmid"),
                    "reviewed": True,
                    "reviewed_date": today,
                })
                if cid and cid in pitch_by_cid:
                    pid = pitch_by_cid[cid]["pitchId"]
                    v = verdict_by_pid.get(pid, {})
                    entry["pitchId"] = pid
                    entry["decision"] = v.get("decision", "evaluated")
                    entry["score"] = v.get("finalScore")
                else:
                    entry["decision"] = "not_selected"
                    entry.pop("score", None)
                    entry.pop("pitchId", None)
                reviewed_db[k] = entry
            save_reviewed_db(reviewed_path, reviewed_db)
            logger.info("Updated reviewed ledger (%d total papers) -> %s", len(reviewed_db), reviewed_path)
        if pending_path:
            for c in candidates:
                pending_queue.pop(candidate_paper_key(c), None)
            save_pending_queue(pending_path, pending_queue)
            logger.info("Updated pending queue (%d remaining) -> %s", len(pending_queue), pending_path)

    if state_path and not args.mock_agents and not has_remaining_candidates:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(cand_hash + "\n", encoding="utf-8")

    must_reads = sum(1 for v in verdicts if v.get("decision") == "must_read")
    logger.info("DONE: evaluated=%d, must_read=%d, output=%s", len(verdicts), must_reads, out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
