#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Adversarial Triage Automated Adversarial Triage Orchestrator (Pure Python Stdlib)

Pipeline:
  candidates/latest.jsonl
    -> Step 1: Searcher (Wet-Lab Hard Scope Gate, <= 300w)  -> 01_pitches.json  -> validate_triage
    -> Optional: fetch_methods.py (OA XML Methods excerpt for shortlisted pitches, fail-safe)
    -> Step 2: Auditor  (Isolated, Study Section 1..5, <= 150w) -> 02_critiques.json -> validate_triage
    -> Step 3: Searcher (1-Round Rebuttal, <= 200w)         -> 03_rebuttals.json -> validate_triage
    -> Step 4: Auditor  (Revised 1..5 + 4-dim rubric, <= 100w)  -> 04_verdict.json  -> validate_triage
    -> Deterministic digest.md rendering (0 LLM Token)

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

from paper_identity import triage_key as paper_key
from review_inputs import public_candidate, selected
import validate_triage as vt
import lab_weekly_literature_digest_security_gates as sg  # noqa: E402

try:
    import fetch_methods as fm  # noqa: E402
except Exception:
    fm = None


DEFAULT_GEMINI_SEARCHER_MODEL = "gemini-helium"
DEFAULT_GEMINI_AUDITOR_MODEL = "gemini-4-neon"
DEFAULT_GEMINI_SEARCHER_THINKING = "medium"
DEFAULT_GEMINI_AUDITOR_THINKING = "medium"
DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def setup_logger(log_file: Optional[Path], level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("lab_weekly_literature_digest_triage_pipeline")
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



def load_reviewed_db(path: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    if not path or not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_reviewed_db(path: Optional[Path], db: Dict[str, Dict[str, Any]]) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(db, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_candidates_compact(jsonl_path: Path, max_candidates: int = 30) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        records.append(
            {
                "title": obj.get("title", ""),
                "journal": obj.get("journal", ""),
                "pub_date": obj.get("pub_date", ""),
                "doi": obj.get("doi", ""),
                "url": obj.get("url", ""),
                "sources": obj.get("sources", []),
                "pmcid": obj.get("pmcid"),
                "oa_fulltext_xml_url": obj.get("oa_fulltext_xml_url"),
                "paper_keywords": (obj.get("paper_keywords") or [])[:8],
                "matched_keywords": (obj.get("matched_keywords") or [])[:10],
                "score": obj.get("score", 0),
                "abstract": (obj.get("abstract") or "")[:1400],
            }
        )
        if len(records) >= max_candidates:
            break
    return records


def extract_pitch_abstracts(
    pitches: List[Dict[str, Any]],
    candidates: List[Dict[str, Any]],
) -> Dict[str, str]:
    """Map bound pitch IDs to this run’s screened abstracts for the final review."""
    by_key: Dict[str, str] = {}
    for c in candidates:
        abs_txt = (c.get("abstract") or "").strip()
        if not abs_txt:
            continue
        by_key[paper_key(c.get("doi"), c.get("title"))] = abs_txt

    out: Dict[str, str] = {}
    for p in pitches:
        pid = p.get("pitchId")
        if not pid:
            continue
        ref = p.get("sourceApiRef") or {}
        abs_txt = by_key.get(paper_key(ref.get("doi"), p.get("title")))
        if abs_txt:
            out[pid] = abs_txt
    return out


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
        max_output_tokens: int = 4096,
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
        # Omit responseMimeType when google_search tool is enabled to avoid API 400 incompatibilities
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
            raise RuntimeError("Gemini returned no candidates")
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
        if self.model.startswith("gpt-6.2-sol"):
            payload["max_completion_tokens"] = payload.pop("max_tokens")
            payload.pop("temperature", None)
        data = self._post_json(url, headers, payload, logger)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI-compatible API returned no choices")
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
    role_default_thinking = ""
    if provider == "gemini" and (model.startswith("gemini-4") or model.startswith("gemini-3") or "helium" in model):
        role_default_thinking = (
            DEFAULT_GEMINI_SEARCHER_THINKING if prefix == "SEARCHER" else DEFAULT_GEMINI_AUDITOR_THINKING
        )
    thinking_level = (
        cli_thinking
        or os.environ.get(f"{prefix}_THINKING_LEVEL")
        or os.environ.get("LLM_THINKING_LEVEL")
        or role_default_thinking
    ).strip().lower() or None
    return LLMClient(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        thinking_level=thinking_level,
    )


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
        sg.guard_response(raw)
        try:
            parsed = extract_json_payload(raw)
        except Exception as e:
            errors = [f"Output was not valid JSON array: {e}"]
            parsed = None
        else:
            errors = validator(parsed)

        if not errors:
            logger.info("[%s] PASS validation (%d item(s)).", stage_name, len(parsed) if isinstance(parsed, list) else 1)
            return parsed

        logger.warning("[%s] Validation failed (%d error(s)): %s", stage_name, len(errors), "; ".join(errors[:5]))
        if attempt > max_retries:
            raise RuntimeError(f"Stage '{stage_name}' failed validation after {max_retries + 1} attempts: {errors}")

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
    """Query Europe PMC REST API for an OA/preprint fullTextXML URL.
    Returns (xml_url, source_label, matched_doi) or None.
    """
    params = urllib.parse.urlencode({
        "query": query,
        "format": "json",
        "resultType": "core",
        "pageSize": "5",
    })
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?{params}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "LabWeeklyLiteratureDigest-TriagePipeline/1.2 (EuropePMC Methods Fallback)"},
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

        # Stage A: Official OA XML (candidate metadata -> Europe PMC exact DOI lookup)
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

        # Stage B: Deterministic Preprint / OA Fallback by exact title match (only if Stage A has no hit)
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


def candidate_title(c):
    visible = sg.sanitize_text_gate3(str(c.get("title", "")))[0]
    return sg.strip_llm_control_tokens_gate4(visible)[0][:300]


def bind_pitches(pitches, candidates):
    """Require one unique source per pitch. Never use model-supplied source metadata."""
    by_identity = {}
    for c in candidates:
        key = paper_key(c.get("doi"), c["title"])
        by_identity.setdefault(key, []).append(c)
    used = set()
    for pitch in pitches:
        ref = pitch["sourceApiRef"]
        key = paper_key(ref.get("doi"), pitch["title"])
        matches = by_identity.get(key, [])
        if len(matches) != 1 or key in used:
            raise ValueError("Unmatched, ambiguous or duplicate nomination")
        c = matches[0]
        if " ".join(c["title"].casefold().split()) != " ".join(pitch["title"].casefold().split()):
            raise ValueError("Nomination title does not match candidate")
        used.add(key)
        pitch["title"] = c["title"]
        source = {k: c[k] for k in ("doi", "url", "journal", "pmcid") if c.get(k)}
        if c.get("sources"):
            source["api"] = c["sources"][0]
        if not source.get("doi") and not source.get("url"):
            raise ValueError("Missing original source")
        pitch["sourceApiRef"] = source


def publish_report(stage: Path, dest: Path, pool: Path, max_pitches: int, max_shortlist: int):
    """Rebuild the report using only validated records and the published source batch."""
    candidates = load_candidates_compact(pool, max_candidates=sys.maxsize)
    for c in candidates:
        c["title"] = candidate_title(c)
    docs = {}
    stages = (("pitch", "01_pitches.json"), ("critique", "02_critiques.json"),
              ("rebuttal", "03_rebuttals.json"), ("verdict", "04_verdict.json"))
    for name, filename in stages:
        raw = vt.load_json(stage / filename)
        errors, data = sg.validate_triage_hop(
            name, raw, pitches=docs.get("pitch"), critiques=docs.get("critique"),
            max_pitches=max_pitches, max_shortlist=max_shortlist,
        )
        if errors:
            raise ValueError(f"Publication blocked by {name} validation")
        if name == "pitch":
            bind_pitches(data, candidates)
            errors, data = sg.validate_triage_hop(name, data, max_pitches=max_pitches)
            if errors:
                raise ValueError("Invalid published source metadata")
        elif {p["pitchId"] for p in data} != {p["pitchId"] for p in docs["pitch"]}:
            raise ValueError(f"Incomplete {name} coverage")
        docs[name] = data
    dest.mkdir(parents=True, exist_ok=True)
    for name, filename in stages:
        (dest / filename).write_text(json.dumps(docs[name], ensure_ascii=False, indent=2), encoding="utf-8")
    (dest / "digest.md").write_text(vt.render_digest(dest), encoding="utf-8")
    (dest / "digest.html").write_text(vt.render_digest_html(dest), encoding="utf-8")


def build_step1_prompt(candidates, max_pitches=20):
    return json.dumps(dict(stage="pitch", candidates=candidates, max_pitches=max_pitches), ensure_ascii=False)


def build_step2_prompt(pitches):
    return json.dumps(dict(stage="critique", pitches=pitches), ensure_ascii=False)


def build_step3_prompt(pitches, critiques, methods_excerpts, *, candidates, max_pitches):
    return json.dumps(dict(stage="rebuttal", pitches=pitches, critiques=critiques,
                           methods=methods_excerpts, candidates=candidates, max_pitches=max_pitches),
                      ensure_ascii=False)


def build_step4_prompt(pitches, critiques, rebuttals, max_shortlist,
                       methods_excerpts=None, proxy_cards_block="", *, pitch_abstracts):
    return json.dumps(dict(stage="verdict", pitches=pitches, critiques=critiques,
                           rebuttals=rebuttals, max_shortlist=max_shortlist,
                           methods=methods_excerpts, evidence=proxy_cards_block,
                           abstracts=pitch_abstracts), ensure_ascii=False)


def build_mock_triage_data() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Generate deterministic mock 01..04 JSON data to test validation, HTML rendering, push & issue creation with 0 LLM tokens."""
    pitches = [
        {
            "pitchId": "mock_01",
            "title": "[MOCK] High-Fidelity Cas9 Trans-Nuclease SNV Detection Assay",
            "sourceApiRef": {"api": "crossref", "journal": "Nature Methods", "doi": "10.1000/mock.smith.01", "url": "https://doi.org/10.1000/mock.smith.01"},
            "integrationMode": "existing_feature_update",
            "digestJustification": "Extends LabWeeklyLiteratureDigest existing CRISPR/Cas guide designer with a Cas9 R691A trans-cleavage mismatch checkpoint—ships cleanly as a variant preset update rather than a standalone plugin.",
            "biochemRules": ["Mismatch at -14 upstream of NGG PAM suppresses trans-cleavage", "18 nt truncated crRNA + Cas9 R691A"],
            "needsKernelRfc": False,
            "demandSignal": "Mock wet-lab diagnostic assay for pipeline smoke test",
            "summary": "Mock pitch generated in --mock-agents mode (0 LLM tokens) to verify downstream validation, Markdown/HTML digest rendering, and GitHub Actions publishing.",
        },
        {
            "pitchId": "mock_02",
            "title": "[MOCK] Custom Non-Commercial Sugar-Modified Oligo Synthesis",
            "sourceApiRef": {"api": "pubmed", "journal": "bioRxiv", "doi": "10.1000/mock.oligo.02", "url": "https://doi.org/10.1000/mock.oligo.02"},
            "integrationMode": "new_plugin",
            "digestJustification": "Proposes custom non-commercial sugar-modified oligo synthesis rules; high potential only if commercial phosphoramidites become available.",
            "biochemRules": ["3'-terminal modification improves exonuclease resistance"],
            "needsKernelRfc": False,
            "demandSignal": "Mock rejected candidate for filter/UI verification",
            "summary": "Mock low-utility candidate generated in --mock-agents mode to verify multi-status badges and filtering in digest.html.",
        },
    ]
    critiques = [
        {
            "pitchId": "mock_01",
            "preliminaryScore": 3,
            "questions": [{"id": "Q1", "question": "Does the -14 checkpoint hold for wobble rG:dT pairs?"}],
            "comment": "Borderline pending wobble-pair edge-case clarification.",
        },
        {
            "pitchId": "mock_02",
            "preliminaryScore": 2,
            "questions": [{"id": "Q1", "question": "Are phosphoramidites commercially available?"}],
            "comment": "Likely requires custom organic synthesis.",
        },
    ]
    rebuttals = [
        {
            "pitchId": "mock_01",
            "answers": [{"id": "Q1", "response": "Conceded; MVP flags wobble pairs with an explicit UI warning.", "evidenceUrl": "https://doi.org/10.1000/mock.smith.01"}],
            "summary": "Narrowed MVP safely to native PAM loci with wobble warnings.",
        },
        {
            "pitchId": "mock_02",
            "answers": [{"id": "Q1", "response": "Conceded; requires custom in-house synthesis.", "evidenceUrl": "https://doi.org/10.1000/mock.oligo.02"}],
            "summary": "No commercial supply available.",
        },
    ]
    verdicts = [
        {
            "pitchId": "mock_01",
            "finalScore": 4,
            "venueConfidence": 5,
            "recommendedIntegration": "existing_feature_update",
            "rubric": {"biochemClarity": 5, "kernelReadiness": 4, "userDemand": 4, "maintenanceSafety": 5},
            "decision": "shortlisted",
            "rationale": "Raised from 3 to 4: clean MVP scope narrowing resolves Q1 risk.",
        },
        {
            "pitchId": "mock_02",
            "finalScore": 1,
            "venueConfidence": 2,
            "recommendedIntegration": "none",
            "rubric": {"biochemClarity": 2, "kernelReadiness": 1, "userDemand": 1, "maintenanceSafety": 2},
            "decision": "rejected",
            "rationale": "Dropped from 2 to 1: custom synthesis blocks routine wet-lab adoption.",
        },
    ]
    return pitches, critiques, rebuttals, verdicts


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Adversarial Triage Automated Adversarial Triage Orchestrator")
    parser.add_argument("--selection", type=Path, help="Public batch selection manifest")
    parser.add_argument("--candidates", required=True, help="Path to candidates/latest.jsonl")
    parser.add_argument("--output-dir", required=True, help="Directory to write 01..04 JSONs and digest.md")
    parser.add_argument("--state-file", help="Optional path to last_triaged_sha256.txt for idempotency")
    parser.add_argument("--reviewed-db", help="Path to unified reviewed_papers.json tracking per-paper review state")
    parser.add_argument("--force", action="store_true", help="Run even if candidates SHA-256 matches state-file")
    parser.add_argument("--mock-agents", action="store_true", help="Skip LLM API calls (0 tokens) and run downstream validation + MD/HTML rendering with mock data")
    parser.add_argument("--max-candidates", type=int, default=int(os.environ.get("MAX_CANDIDATES") or 100), help="Max candidates fed to Searcher (default 100)")
    parser.add_argument("--max-pitches", type=int, default=int(os.environ.get("MAX_PITCHES") or 20), help="Max pitches selected by Searcher for adversarial review (default 20)")
    parser.add_argument("--max-shortlist", type=int, default=int(os.environ.get("MAX_SHORTLIST") or 10), help="Max shortlisted pitches (default 10)")
    parser.add_argument("--max-retries", type=int, default=2, help="Max repair retries per stage on validation failure")
    parser.add_argument("--fetch-methods", action="store_true", default=True, help="Fetch OA XML Methods excerpts for pitches")
    parser.add_argument("--no-fetch-methods", dest="fetch_methods", action="store_false")
    parser.add_argument("--searcher-provider", help="Override Searcher provider (gemini|openai)")
    parser.add_argument("--searcher-model", help="Override Searcher model name")
    parser.add_argument("--auditor-provider", help="Override Auditor provider (gemini|openai)")
    parser.add_argument("--auditor-model", help="Override Auditor model name")
    parser.add_argument("--searcher-thinking", help="Thinking level for Searcher (e.g. low|medium|high|xhigh)")
    parser.add_argument("--auditor-thinking", help="Thinking level for Auditor (e.g. low|medium|high|xhigh)")
    parser.add_argument(
        "--google-search",
        choices=["off", "proxy", "rebuttal", "all"],
        default=os.environ.get("GOOGLE_SEARCH_MODE", "proxy").strip().lower() or "proxy",
        help="Rebuttal search mode: proxy (default, L3 Tier-1 EuropePMC proxy + Watchdog) | off | rebuttal (Gemini search) | all",
    )
    parser.add_argument("--log-file", help="Optional log file path")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logger = setup_logger(Path(args.log_file) if args.log_file else None, args.log_level)
    cand_path = Path(args.candidates)
    if not cand_path.exists():
        logger.error("Candidates file not found: %s", cand_path)
        return 2

    cand_hash = sha256_file(cand_path)
    state_path = Path(args.state_file) if args.state_file else None
    if state_path and state_path.exists() and not args.force and not args.mock_agents:
        prev_hash = state_path.read_text(encoding="utf-8").strip()
        if prev_hash == cand_hash:
            logger.info("SKIP: candidates/latest.jsonl unchanged (sha256=%s). 0 LLM tokens spent.", cand_hash[:12])
            return 0

    reviewed_path = Path(args.reviewed_db) if args.reviewed_db else None
    reviewed_db = load_reviewed_db(reviewed_path)

    all_candidates = load_candidates_compact(cand_path, max_candidates=sys.maxsize if args.selection else args.max_candidates)
    if args.force or args.mock_agents:
        candidates = all_candidates
    else:
        candidates = [
            c for c in all_candidates
            if not (reviewed_db.get(paper_key(c.get("doi"), c.get("title"))) or {}).get("stage2a_reviewed")
        ]
    candidates = selected(candidates, args.selection, cand_path)[:args.max_candidates]
    skipped_cnt = len(all_candidates) - len(candidates)
    if skipped_cnt > 0:
        logger.info("Filtered out %d already-reviewed candidate(s) via reviewed_papers.json.", skipped_cnt)
    if not candidates:
        logger.info("SKIP: no unreviewed candidates left. 0 LLM tokens spent.")
        return 0

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.mock_agents:
        logger.info("[mock-agents] Skipping LLM API calls (0 tokens); validating mock 01..04 JSONs...")
        pitches, critiques, rebuttals, verdicts = build_mock_triage_data()
        canary_token = ""
        mock_allowed_urls = [
            ((p.get("sourceApiRef") or {}).get("url") or "") for p in pitches if isinstance(p, dict)
        ]
        for stage, errs in (
            ("pitch", sg.make_hardened_validator("pitch", max_pitches=args.max_pitches, canary_token=canary_token)(pitches)),
            ("critique", sg.make_hardened_validator("critique", pitches=pitches, canary_token=canary_token)(critiques)),
            ("rebuttal", sg.make_hardened_validator("rebuttal", critiques=critiques, allowed_evidence_urls=mock_allowed_urls, canary_token=canary_token)(rebuttals)),
            ("verdict", sg.make_hardened_validator("verdict", critiques=critiques, max_shortlist=args.max_shortlist, canary_token=canary_token)(verdicts)),
        ):
            if errs:
                raise RuntimeError(f"Mock {stage} failed validation: {errs}")
        (out_dir / "01_pitches.json").write_text(json.dumps(pitches, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "02_critiques.json").write_text(json.dumps(critiques, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "03_rebuttals.json").write_text(json.dumps(rebuttals, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out_dir / "04_verdict.json").write_text(json.dumps(verdicts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        canary_token = sg.github_secrets.canary()
        searcher_base_sys = sg.github_secrets.secret("SEARCHER_SYSTEM_PROMPT")
        auditor_base_sys = sg.github_secrets.secret("AUDITOR_SYSTEM_PROMPT")
        sg.github_secrets.directive()
        searcher = build_client("searcher", args.searcher_provider, args.searcher_model, args.searcher_thinking)
        auditor = build_client("auditor", args.auditor_provider, args.auditor_model, args.auditor_thinking)

        # L1 + optional L2 Watchdog in-memory sanitization of candidate pool
        ingress_flt = sg.IngressSecurityFilter(max_chars=4000, max_per_domain_per_day=500, require_biotech_domain=False, enable_dedup=False)
        watchdog = sg.WatchdogClient(canary_token=canary_token, logger=logger)
        sanitized_candidates: List[Dict[str, Any]] = []
        for c in candidates:
            raw_blob = f"{c.get('title', '')}\n{c.get('abstract', '')}".strip()
            res = ingress_flt.process(raw_blob, source_url=c.get("url") or "")
            if not res.accepted:
                continue
            c_clean = public_candidate(c)
            c_clean["title"] = candidate_title(c)
            if watchdog.is_active:
                ok_w, w_sum, _ = watchdog.rewrite_single(res.cleaned_text)
                if not ok_w:
                    continue
                c_clean["abstract"] = w_sum
                c_clean["abstractSourceType"] = "watchdog_rewritten"
            else:
                c_clean["abstract"] = res.cleaned_text
                c_clean["abstractSourceType"] = "sanitized_primary"
            sanitized_candidates.append(c_clean)
        candidates = sanitized_candidates
        if not candidates:
            logger.info("SKIP: all candidates filtered by L1/L2 security gates.")
            return 0

        # Step 1: Searcher Pitch (L5 defensive prompt + L2 random envelope + L4 hardened validator)
        step1_wrapped, step1_tag = sg.wrap_untrusted_text(
            build_step1_prompt(candidates, max_pitches=args.max_pitches)
        )
        validate_pitch = sg.make_hardened_validator(
            "pitch", max_pitches=args.max_pitches, canary_token=canary_token
        )

        def validate_bound_pitch(items):
            errors = validate_pitch(items)
            if errors:
                return errors
            try:
                bind_pitches(items, candidates)
            except (ValueError, KeyError, AttributeError, TypeError):
                return ["Each nomination must match a unique candidate by title and DOI."]
            return validate_pitch(items)

        pitches = run_validated_stage(
            "pitch",
            searcher,
            sg.build_defensive_system_prompt(searcher_base_sys, role="searcher", canary_token=canary_token, delimiter_tag=step1_tag),
            step1_wrapped,
            validate_bound_pitch,
            args.max_retries,
            logger,
            use_google_search=(args.google_search == "all"),
        )
        (out_dir / "01_pitches.json").write_text(json.dumps(pitches, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # Optional OA Methods enrichment (0 LLM Token + L1 sanitized)
        methods_excerpts = (
            enrich_methods_for_pitches(pitches, candidates, max_words=800, logger=logger) if args.fetch_methods else {}
        )

        # Step 2: Independent Auditor Critique (isolated fresh request)
        step2_wrapped, step2_tag = sg.wrap_untrusted_text(build_step2_prompt(pitches))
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

        # Pass OA Methods excerpts through L2 Watchdog if active
        if watchdog.is_active and methods_excerpts:
            clean_methods: Dict[str, str] = {}
            for pid, txt in methods_excerpts.items():
                ok_w, w_sum, _ = watchdog.rewrite_single(txt)
                if ok_w:
                    clean_methods[pid] = w_sum
            methods_excerpts = clean_methods

        # Optional L3 Rebuttal One-Way Search Proxy (air-gapped Searcher -> Tier-1 EuropePMC -> L1+L2 Watchdog)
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
                proxy_cards_block = "\nEvidence: " + json.dumps(all_cards, ensure_ascii=False)

        # Reuse only this run's screened first-round pool, with a fresh envelope.
        step3_wrapped, step3_tag = sg.wrap_untrusted_text(
            build_step3_prompt(
                pitches,
                critiques,
                methods_excerpts,
                candidates=candidates,
                max_pitches=args.max_pitches,
            )
            + proxy_cards_block
        )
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

        # Step 4: Auditor Final Verdict (includes sanitized Methods excerpts & proxy evidence cards for cross-checking)
        source_type = "watchdog_rewritten" if watchdog.is_active else "sanitized_primary"
        pitch_abstracts = {
            pid: {"text": text, "sourceType": source_type}
            for pid, text in extract_pitch_abstracts(pitches, candidates).items()
        }
        step4_wrapped, step4_tag = sg.wrap_untrusted_text(
            build_step4_prompt(
                pitches,
                critiques,
                rebuttals,
                args.max_shortlist,
                methods_excerpts=methods_excerpts,
                proxy_cards_block=proxy_cards_block,
                pitch_abstracts=pitch_abstracts,
            )
        )
        verdicts = run_validated_stage(
            "verdict",
            auditor,
            sg.build_defensive_system_prompt(auditor_base_sys, role="auditor", canary_token=canary_token, delimiter_tag=step4_tag),
            step4_wrapped,
            sg.make_hardened_validator("verdict", critiques=critiques, max_shortlist=args.max_shortlist, canary_token=canary_token),
            args.max_retries,
            logger,
            use_google_search=(args.google_search == "all"),
        )
        (out_dir / "04_verdict.json").write_text(json.dumps(verdicts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Step 5: Deterministic Digest Rendering (0 LLM Token)
    digest_md = vt.render_digest(out_dir)
    (out_dir / "digest.md").write_text(digest_md, encoding="utf-8")
    if hasattr(vt, "render_digest_html"):
        digest_html = vt.render_digest_html(out_dir)
        (out_dir / "digest.html").write_text(digest_html, encoding="utf-8")
        logger.info("Rendered digest -> %s & %s", out_dir / "digest.md", out_dir / "digest.html")
    else:
        logger.warning("validate_triage.py is outdated (missing render_digest_html); skipped digest.html.")

    if state_path and not args.mock_agents:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(cand_hash + "\n", encoding="utf-8")

    if reviewed_path and not args.mock_agents:
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        verdict_by_pid = {v["pitchId"]: v for v in verdicts}
        pitch_by_key = {}
        for p in pitches:
            ref = p.get("sourceApiRef") or {}
            pitch_by_key[paper_key(ref.get("doi"), p.get("title"))] = p
        for c in candidates:
            k = paper_key(c.get("doi"), c.get("title"))
            entry = reviewed_db.get(k, {})
            entry.update({
                "title": c.get("title", entry.get("title", "")),
                "doi": c.get("doi", entry.get("doi", "")),
                "stage2a_reviewed": True,
                "stage2a_date": today,
            })
            if k in pitch_by_key:
                pid = pitch_by_key[k]["pitchId"]
                v = verdict_by_pid.get(pid, {})
                entry["pitchId"] = pid
                entry["stage2a_decision"] = v.get("decision", "evaluated")
                entry["stage2a_score"] = v.get("finalScore")
            else:
                entry.setdefault("stage2a_decision", "not_selected")
            reviewed_db[k] = entry
        save_reviewed_db(reviewed_path, reviewed_db)
        logger.info("Updated reviewed ledger (%d total papers) -> %s", len(reviewed_db), reviewed_path)

    shortlisted = sum(1 for v in verdicts if v.get("decision") == "shortlisted")
    logger.info("DONE: evaluated=%d, shortlisted=%d, output=%s", len(verdicts), shortlisted, out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())