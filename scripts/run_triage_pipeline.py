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



def paper_key(doi: Optional[str], title: Optional[str]) -> str:
    d = (doi or "").strip().lower()
    if d:
        d = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", d)
        return f"doi:{d}"
    t = re.sub(r"[^a-z0-9]+", "", (title or "").lower())
    return f"title:{hashlib.sha256(t.encode('utf-8')).hexdigest()[:16]}"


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
    """Map selected pitchId -> original sanitized candidate abstract for Step 3 rebuttal grounding."""
    by_key: Dict[str, str] = {}
    for c in candidates:
        abs_txt = (c.get("abstract") or "").strip()
        if not abs_txt:
            continue
        by_key[paper_key(c.get("doi"), c.get("title"))] = abs_txt
        if c.get("title"):
            by_key[paper_key(None, c.get("title"))] = abs_txt

    out: Dict[str, str] = {}
    for p in pitches:
        pid = p.get("pitchId")
        if not pid:
            continue
        ref = p.get("sourceApiRef") or {}
        abs_txt = by_key.get(paper_key(ref.get("doi"), p.get("title"))) or by_key.get(paper_key(None, p.get("title")))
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
                err_body = e.read().decode("utf-8", errors="replace")[:400]
                last_err = RuntimeError(f"HTTP {e.code} from {self.provider}: {err_body}")
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    wait = 2.0 * attempt
                    logger.warning("[%s] HTTP %d (attempt %d/3), retrying in %.1fs...", self.provider, e.code, attempt, wait)
                    time.sleep(wait)
                    continue
                raise last_err
            except Exception as e:
                last_err = e
                if attempt < 3:
                    wait = 2.0 * attempt
                    logger.warning("[%s] Request error (attempt %d/3): %s, retrying in %.1fs...", self.provider, attempt, e, wait)
                    time.sleep(wait)
                    continue
                raise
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
            raise RuntimeError(f"Gemini returned no candidates: {json.dumps(data)[:300]}")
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
            raise RuntimeError(f"OpenAI-compatible API returned no choices: {json.dumps(data)[:300]}")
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


# System prompts are intentionally omitted from source code and MUST be loaded from private Secrets:
#   - SEARCHER_SYSTEM_PROMPT
#   - AUDITOR_SYSTEM_PROMPT
SEARCHER_SYSTEM = ""
AUDITOR_SYSTEM = ""


def build_step1_prompt(candidates: List[Dict[str, Any]], max_pitches: int = 20) -> str:
    return (
        f"Task: Select up to {max_pitches} highest-value candidates from the candidate pool below and produce `01_pitches.json`.\n\n"
        "LabWeeklyLiteratureDigest MOLECULAR-TECHNIQUE HARD SCOPE GATE (STRICT PLATFORM FIT):\n"
        "- INCLUDE ONLY original wet-lab molecular biology techniques directly implementable as LabWeeklyLiteratureDigest sequence/construct/reaction "
        "design plugins across these 5 core pillars:\n"
        "  1) Sequence & Construct Engineering: cloning, DNA/RNA assembly, mutagenesis, CRISPR/Cas/base/prime editing constructs, "
        "recombinase/integrase/transposase site rules.\n"
        "  2) Nucleic Acid Modifications & Chemistry: site-specific DNA/RNA chemical or enzymatic modifications, phosphoramidite/sugar/"
        "backbone/base edits, bioconjugation, IVT/capping/tailing/circularization rules.\n"
        "  3) Oligo Hybridization & Primer/Probe Systems: PCR/isothermal primers, FISH/HCR/padlock/splint/toehold/molecular-beacon "
        "probes, mismatch discrimination, hybridization kinetics, or nucleic-acid strand/origami design.\n"
        "  4) Specialized Molecular-Biology Enzymes: novel or engineered nucleases, nickases, ligases, polymerases, reverse "
        "transcriptases, deaminases, methyltransferases, recombinases, topoisomerases, or ribozymes/DNAzymes with actionable "
        "sequence/motif/substrate/overhang rules.\n"
        "  5) Molecular Topology & Structural Manipulation: circularization, nicking, supercoiling, branching, catenation, "
        "sticky-end geometry, or actionable secondary-structure motifs (hairpins, G4, aptamers) directly mapped onto sequences.\n"
        "- STRICTLY EXCLUDE (NEVER PITCH, EVEN IF SCIENTIFICALLY INTERESTING):\n"
        "  * Protein folding/unfolding dynamics, conformational changes, allostery, cryo-EM/X-ray/NMR structural biology, "
        "proteomics/PPI mapping, phase separation/condensates, or de novo protein/binder design lacking nucleic-acid sequence/"
        "enzyme-substrate design rules.\n"
        "  * Pure bioinformatics/computational tools (sequencing pipelines, alignment/variant callers, single-cell/spatial analysis, "
        "AI/deep-learning predictors, databases/web servers).\n"
        "  * Pure cellular/physiological/disease mechanism discoveries, microscopy/imaging stains, clinical cohorts, or hardware/"
        "microfluidics/general materials unrelated to sequence-level molecular techniques.\n"
        "- Quality over quota: If fewer than 3 candidates truly fit LabWeeklyLiteratureDigest's 5 pillars, output ONLY those that qualify (even 0 or 1). "
        "NEVER pad with protein-folding, structural-biology, mechanism, or bioinformatics papers.\n"
        "- VENUE REPUTATION PRIORITY (NOT IMPACT FACTOR): Among qualifying LabWeeklyLiteratureDigest molecular-technique papers, prioritize venues with "
        "stronger molecular-biology peer-review rigor and wet-lab reproducibility reputation (e.g., Nature/Science/Cell/Nature Methods/"
        "Nature Biotechnology/Molecular Cell/Nature Chemical Biology/NAR/JACS/Angewandte/Nature Protocols > respected specialist journals "
        "like RNA/ACS Synthetic Biology/Cell Systems/Genome Research/Analytical Chemistry/PNAS > high-volume journals like Nature Communications/"
        "Science Advances > unreviewed preprints like bioRxiv or lower-vetting venues). Always copy `journal` verbatim into `sourceApiRef.journal`.\n\n"
        "- LabWeeklyLiteratureDigest PRODUCT-FIT & INTEGRATION MODE GATE (MANDATORY FOR EVERY PITCH):\n"
        "  Before pitching any paper, explicitly answer WHY it belongs in LabWeeklyLiteratureDigest:\n"
        "  1) Does it fill an unimplemented core LabWeeklyLiteratureDigest capability gap, or offer concrete high-upside future potential? (Do not pitch mere academic curiosity.)\n"
        "  2) Should this be a version update to an EXISTING LabWeeklyLiteratureDigest feature (`\"existing_feature_update\"`—e.g., adding a new engineered enzyme/variant, "
        "base-editor window, motif/overhang preset, or probe parameter to an existing designer) rather than a bloated standalone plugin (`\"new_plugin\"`)?\n"
        "  Record your decision in `integrationMode` (`\"new_plugin\"` | `\"existing_feature_update\"`) and explain both points concisely in `digestJustification`.\n\n"
        "HARD WORD LIMIT: Each pitch `summary` MUST be <= 300 English words.\n"
        "Schema per item:\n"
        '{"pitchId":"pitch_01","title":"...","sourceApiRef":{"api":"...","journal":"...","doi":"...","url":"..."},'
        '"integrationMode":"existing_feature_update","digestJustification":"Why LabWeeklyLiteratureDigest needs this (core gap vs. potential) and why update vs. new plugin.",'
        '"biochemRules":["rule 1","rule 2"],"needsKernelRfc":false,"demandSignal":"...","summary":"<= 300 words"}\n\n'
        f"Candidate Pool JSON:\n{json.dumps(candidates, ensure_ascii=False)}"
    )


def build_step2_prompt(pitches: List[Dict[str, Any]]) -> str:
    return (
        "Task: Critically evaluate EVERY pitch in `01_pitches.json` and produce `02_critiques.json`.\n\n"
        "LabWeeklyLiteratureDigest HARD SCOPE AUTO-REJECT: LabWeeklyLiteratureDigest strictly serves nucleic-acid molecular techniques—sequence/construct engineering, "
        "nucleic-acid modifications, oligo hybridization/primers/probes, specialized molecular-biology enzymes with sequence/substrate "
        "rules, and molecular topology (circularization, nicking, supercoiling, overhangs, secondary structures).\n"
        "If ANY pitch is off-topic—even if scientifically impressive—such as protein folding/conformational changes, structural "
        "biology, proteomics, pure cellular/disease mechanism discoveries, pure bioinformatics/AI predictors, or hardware/materials "
        "without actionable sequence/enzyme/oligo/topology design rules, assign `preliminaryScore: 1` and flag `SCOPE VIOLATION` immediately.\n\n"
        "VENUE REPUTATION WEIGHTING (NOT IMPACT FACTOR): Factor `sourceApiRef.journal` peer-review rigor and molecular-biology "
        "community reputation into your technical skepticism—apply stricter scrutiny to unreviewed preprints (bioRxiv) or lower-vetting "
        "venues than to gold-standard peer-reviewed venues, without ever letting journal prestige excuse a SCOPE VIOLATION.\n\n"
        "Scoring Scale (`preliminaryScore`, integer 1..5, 5 = best; revisable after rebuttal):\n"
        "5=Exceptional LabWeeklyLiteratureDigest fit, 4=Strong LabWeeklyLiteratureDigest fit, 3=Borderline, 2=Weak, 1=Poor/Scope Violation.\n"
        "LabWeeklyLiteratureDigest PRODUCT-FIT AUDIT: Challenge `digestJustification` and `integrationMode`—verify whether LabWeeklyLiteratureDigest genuinely needs this "
        "(unimplemented core gap or clear upside potential) and flag if the Searcher over-proposes `new_plugin` when a simple "
        "`existing_feature_update` (e.g., adding a new enzyme/variant/motif table entry) suffices.\n"
        "For each pitch, raise 1 to 3 sharp blocking technical/product-fit questions (`Q1..Q3`).\n"
        "HARD WORD LIMIT: For each pitch, `comment` + all `questions[].question` combined MUST be <= 150 English words.\n"
        "Schema per item:\n"
        '{"pitchId":"pitch_01","preliminaryScore":3,"questions":[{"id":"Q1","question":"..."}],"comment":"..."}\n\n'
        f"01_pitches.json:\n{json.dumps(pitches, ensure_ascii=False)}"
    )


def build_step3_prompt(
    pitches: List[Dict[str, Any]],
    critiques: List[Dict[str, Any]],
    methods_excerpts: Dict[str, str],
    pitch_abstracts: Optional[Dict[str, str]] = None,
) -> str:
    abstracts_block = (
        f"\n\nOriginal Candidate Abstracts (by pitchId, sanitized; use facts stated here if omitted from pitch summary):\n"
        f"{json.dumps(pitch_abstracts, ensure_ascii=False)}"
        if pitch_abstracts
        else ""
    )
    methods_block = (
        f"\n\nOA Full-Text Methods Excerpts (by pitchId, use only facts stated here):\n{json.dumps(methods_excerpts, ensure_ascii=False)}"
        if methods_excerpts
        else ""
    )
    return (
        "Task: Write a single-round, evidence-backed rebuttal (`03_rebuttals.json`) answering EVERY pitch and EVERY "
        "blocking question (`Q1..Q3`) from `02_critiques.json` 1-to-1.\n\n"
        "Rules:\n"
        "- FULL-TEXT METHODS LOOKUP (WHEN SEARCH IS ENABLED, MAX 2 ATTEMPTS): When web/Google Search is enabled and "
        "the full-text Methods excerpt for a pitch is not already provided below, you may make AT MOST 2 lookup attempts per pitch:\n"
        "  1) Attempt 1 (Journal / Official Record): Target the original published paper (via DOI, title, publisher page, or PMC/Europe PMC) "
        "to inspect its concrete Methods/protocol details.\n"
        "  2) Attempt 2 (Preprint / OA Fallback — ONLY if Attempt 1 is paywalled or lacks Methods): Run ONE additional search specifically "
        "for an open-access preprint or repository version of the same paper (bioRxiv, chemRxiv, medRxiv, Research Square, or PMC/Europe PMC, "
        "using exact paper title + author) to retrieve full Methods/protocol parameters.\n"
        "  Do NOT exceed 2 lookup attempts per pitch. If both are inaccessible or omit the requested parameter, fall back immediately to the "
        "provided abstract/excerpt and clearly note when a parameter is sourced from a preprint rather than the peer-reviewed version.\n"
        "- Cite the paper's DOI/URL (or retrieved full-text URL) in `evidenceUrl` for every answer.\n"
        "- If a concern still cannot be resolved from the retrieved Methods or abstract/excerpt, concede honestly or narrow the MVP scope. "
        "NEVER fabricate data, benchmarks, or URLs.\n"
        "- HARD WORD LIMIT: For each pitch, `summary` + all `answers[].response` combined MUST be <= 200 English words.\n"
        "Schema per item:\n"
        '{"pitchId":"pitch_01","answers":[{"id":"Q1","response":"...","evidenceUrl":"https://doi.org/..."}],"summary":"..."}\n\n'
        f"01_pitches.json:\n{json.dumps(pitches, ensure_ascii=False)}\n\n"
        f"02_critiques.json:\n{json.dumps(critiques, ensure_ascii=False)}"
        f"{abstracts_block}"
        f"{methods_block}"
    )


def build_step4_prompt(
    pitches: List[Dict[str, Any]],
    critiques: List[Dict[str, Any]],
    rebuttals: List[Dict[str, Any]],
    max_shortlist: int,
    methods_excerpts: Optional[Dict[str, str]] = None,
    proxy_cards_block: str = "",
) -> str:
    methods_block = (
        f"\n\nOA Full-Text Methods Excerpts (by pitchId, sanitized — cross-check Searcher claims against this):\n"
        f"{json.dumps(methods_excerpts, ensure_ascii=False)}"
        if methods_excerpts
        else ""
    )
    return (
        "Task: Issue your final Study Section verdict (`04_verdict.json`) for EVERY pitch.\n\n"
        "Rules:\n"
        "- Revise `preliminaryScore` into `finalScore` (integer 1..5, 5 = best) based on rebuttal evidence. "
        "Cross-check Searcher rebuttal claims against the sanitized Methods excerpts and evidence cards below when present. "
        "Any pitch failing the LabWeeklyLiteratureDigest Molecular-Technique Hard Scope Gate (e.g., protein folding/conformational changes, "
        "structural biology, pure mechanism, or pure bioinformatics without actionable sequence/modification/oligo/enzyme/topology "
        "design rules) MUST remain `finalScore: 1` and `\"rejected\"`.\n"
        "- Assign `venueConfidence` (integer 1..5) based strictly on journal peer-review rigor & wet-lab community reputation "
        "(NOT raw Impact Factor):\n"
        "  5=Gold-standard molecular/methods venues (Nature, Science, Cell, Nature Methods, Nature Biotechnology, Molecular Cell, "
        "Nature Chemical Biology, Nucleic Acids Research, JACS, Angewandte Chemie, Nature Protocols);\n"
        "  4=Respected domain-specialist peer-reviewed journals (Cell Systems, Cell Chemical Biology, Genome Research, Genome Biology, "
        "RNA, ACS Synthetic Biology, Chemical Science, Analytical Chemistry, PNAS, Bioconjugate Chemistry, The CRISPR Journal, Metabolic Engineering);\n"
        "  3=Solid high-volume/broad or practical protocol journals (Nature Communications, Science Advances, STAR Protocols, "
        "Molecular Therapy - Nucleic Acids, Synthetic Biology, Biotechnology and Bioengineering, BioTechniques);\n"
        "  2=Unreviewed preprints (bioRxiv, chemRxiv, medRxiv) or lower-vetting peer-reviewed journals;\n"
        "  1=Unverified, low-rigor, or questionable/predatory venues.\n"
        "  When choosing among comparable technical candidates for the shortlist, prioritize higher `venueConfidence` (never override the Hard Scope Gate).\n"
        "- Score 4-dimension integer rubric (1..5): `biochemClarity`, `kernelReadiness`, `userDemand`, `maintenanceSafety`.\n"
        f"- HARD QUOTA GATE: Mark at most {max_shortlist} pitches as `\"shortlisted\"`. "
        'Assign others `"needs_kernel_rfc"`, `"deferred"`, or `"rejected"`.\n'
        "- HARD WORD LIMIT: Each `rationale` MUST be <= 100 English words and explicitly note why `finalScore` moved or held.\n"
        "- Set `recommendedIntegration` to `\"new_plugin\"` (warrants a standalone LabWeeklyLiteratureDigest plugin), `\"existing_feature_update\"` "
        "(should be shipped as a version/parameter update to an existing LabWeeklyLiteratureDigest feature rather than a new standalone plugin), or `\"none\"` (for rejected/deferred items).\n"
        "Schema per item:\n"
        '{"pitchId":"pitch_01","finalScore":4,"venueConfidence":5,"recommendedIntegration":"existing_feature_update",'
        '"rubric":{"biochemClarity":5,"kernelReadiness":4,"userDemand":4,"maintenanceSafety":5},'
        '"decision":"shortlisted","rationale":"..."}\n\n'
        f"01_pitches.json:\n{json.dumps(pitches, ensure_ascii=False)}\n\n"
        f"02_critiques.json:\n{json.dumps(critiques, ensure_ascii=False)}\n\n"
        f"03_rebuttals.json:\n{json.dumps(rebuttals, ensure_ascii=False)}"
        f"{methods_block}"
        f"{proxy_cards_block}"
    )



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

    all_candidates = load_candidates_compact(cand_path, max_candidates=args.max_candidates)
    if args.force or args.mock_agents:
        candidates = all_candidates
    else:
        candidates = [
            c for c in all_candidates
            if not (reviewed_db.get(paper_key(c.get("doi"), c.get("title"))) or {}).get("stage2a_reviewed")
        ]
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
        canary_token = os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN", "").strip()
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
        searcher = build_client("searcher", args.searcher_provider, args.searcher_model, args.searcher_thinking)
        auditor = build_client("auditor", args.auditor_provider, args.auditor_model, args.auditor_thinking)
        canary_token = os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN", "").strip()
        searcher_base_sys = sg.load_secret_or_file("SEARCHER_SYSTEM_PROMPT", required=True)
        auditor_base_sys = sg.load_secret_or_file("AUDITOR_SYSTEM_PROMPT", required=True)

        # L1 + optional L2 Watchdog in-memory sanitization of candidate pool
        ingress_flt = sg.IngressSecurityFilter(max_chars=4000, max_per_domain_per_day=500, require_biotech_domain=False, enable_dedup=False)
        watchdog = sg.WatchdogClient(canary_token=canary_token, logger=logger)
        sanitized_candidates: List[Dict[str, Any]] = []
        for c in candidates:
            raw_blob = f"{c.get('title', '')}\n{c.get('abstract', '')}".strip()
            res = ingress_flt.process(raw_blob, source_url=c.get("url") or "")
            if not res.accepted:
                continue
            c_clean = dict(c)
            c_clean["title"] = sg.strip_llm_control_tokens_gate4(sg.sanitize_text_gate3(str(c.get("title", "")))[0])[0][:300]
            if watchdog.is_active:
                ok_w, w_sum, _ = watchdog.rewrite_single(res.cleaned_text)
                if not ok_w:
                    continue
                c_clean["abstract"] = w_sum
            else:
                c_clean["abstract"] = res.cleaned_text
            sanitized_candidates.append(c_clean)
        candidates = sanitized_candidates
        if not candidates:
            logger.info("SKIP: all candidates filtered by L1/L2 security gates.")
            return 0

        # Step 1: Searcher Pitch (L5 defensive prompt + L2 random envelope + L4 hardened validator)
        step1_wrapped, step1_tag = sg.wrap_untrusted_text(
            build_step1_prompt(candidates, max_pitches=args.max_pitches)
        )
        pitches = run_validated_stage(
            "pitch",
            searcher,
            sg.build_defensive_system_prompt(searcher_base_sys, role="searcher", canary_token=canary_token, delimiter_tag=step1_tag),
            step1_wrapped,
            sg.make_hardened_validator("pitch", max_pitches=args.max_pitches, canary_token=canary_token),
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
                proxy_cards_block = (
                    "\n\nVERIFIED TIER-1 EVIDENCE CARDS (L1+L2 Watchdog sanitized; cite ONLY these URLs or original paper DOIs):\n"
                    + json.dumps(all_cards, ensure_ascii=False, indent=2)
                )

        # Recover sanitized original abstracts for selected pitches so Searcher does not lose details from Step 1
        pitch_abstracts = extract_pitch_abstracts(pitches, candidates)

        # Step 3: Searcher 1-Round Rebuttal
        step3_wrapped, step3_tag = sg.wrap_untrusted_text(
            build_step3_prompt(
                pitches,
                critiques,
                methods_excerpts,
                pitch_abstracts=pitch_abstracts,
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
        step4_wrapped, step4_tag = sg.wrap_untrusted_text(
            build_step4_prompt(
                pitches,
                critiques,
                rebuttals,
                args.max_shortlist,
                methods_excerpts=methods_excerpts,
                proxy_cards_block=proxy_cards_block,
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