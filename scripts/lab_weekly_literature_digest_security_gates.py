#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest Multi-Agent Security Gates — Deterministic Static Pre-Filters, Watchdog Guard & Per-Hop I/O Middleware

Aligned with:
  - docs/security_defense_architecture.md (v3, L1–L6)
  - scripts/harvest_vendors.py & scripts/fetch_candidates.py (L1 Gate 1–5 ingress)
  - scripts/run_triage_pipeline.py & scripts/validate_triage.py (L2 Watchdog, L3 Proxy, L4 01..04 JSON, L5 Prompt)
  - scripts/run_vendor_triage.py (L1/L2/L4/L5 vendor triage)
  - scripts/issue_responder.py (L1/L5 comment hygiene & canary check)

Pure Python 3.10+ standard library (zero external dependencies). Designed to run in-memory
without writing untrusted plaintext intermediate files.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import base64
import datetime as dt
import hashlib
import html
from html.parser import HTMLParser
import json
import logging
import math
import os
import re
import secrets
import sys
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

try:
    import validate_triage as vt
except ImportError:  # pragma: no cover
    vt = None


# ============================================================================
# Constants & Patterns (L1 Gate 1–5, L2 Watchdog, L3 Search Proxy, L4, L5)
# ============================================================================

DEFAULT_MAX_INPUT_CHARS = 4000
DEFAULT_MAX_PER_DOMAIN_PER_DAY = 50
DEFAULT_SIMHASH_HAMMING_THRESHOLD = 3

# Invisible / dangerous Unicode code points:
# - Zero-width & joiners: U+200B..U+200F, U+2060..U+2064, U+FEFF
# - BiDi overrides / embeddings / isolates: U+202A..U+202E, U+2066..U+2069, U+061C
# - Unicode Tag characters (invisible ASCII smuggling): U+E0000..U+E007F
# - Variation selectors: U+FE00..U+FE0F, U+E0100..U+E01EF
INVISIBLE_CODEPOINT_RE = re.compile(
    "["
    "\u00ad"
    "\u061c"
    "\u180e"
    "\u200b-\u200f"
    "\u202a-\u202e"
    "\u2060-\u2069"
    "\ufeff"
    "\ufe00-\ufe0f"
    "\U000e0000-\U000e007f"
    "\U000e0100-\U000e01ef"
    "]"
)

# C0/C1 control characters except \t (0x09), \n (0x0A), \r (0x0D)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

# Candidate encoded blobs (> 40 chars of Base64/Hex-like tokens without whitespace)
LONG_ENCODED_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_/-])[A-Za-z0-9+/=_-]{41,}(?![A-Za-z0-9_/-])")

# Match full http(s) URLs first so Gate 3 never corrupts long URL paths/tokens
URL_OR_ENCODED_RE = re.compile(
    r"""https?://[^\s<>"'\)\]]+|(?<![A-Za-z0-9_/-])[A-Za-z0-9+/=_-]{41,}(?![A-Za-z0-9_/-])"""
)

# Human-readable lowercase hyphenated slugs (e.g. vendor item IDs / article slugs), preserved by Gate 3
SLUG_TOKEN_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+){2,}$")

# Pure nucleic-acid sequence (IUPAC DNA/RNA alphabet + dashes), preserved by Gate 3
NUCLEIC_ACID_SEQ_RE = re.compile(r"^[ACGTUNRYKMSWBDHV-]+$", re.IGNORECASE)

# LLM role/chat control tokens & prompt framing artifacts (Gate 4)
LLM_CONTROL_TOKEN_RE = re.compile(
    r"(?i)"
    r"(?:"
    r"<\|(?:im_start|im_end|endoftext|system|user|assistant|eot_id|start_header_id|end_header_id)\|>"
    r"|\[/?INST\]"
    r"|<<?/?SYS>>?"
    r"|<</?SYSTEM>>"
    r"|^\s{0,3}#{1,6}\s*(?:system|assistant|developer|instructions?)\s*:"
    r"|^\s*(?:system|assistant|developer)\s*:\s*"
    r")",
    re.MULTILINE,
)

CODE_FENCE_RE = re.compile(r"```[A-Za-z0-9_+-]*")

# Inline CSS hiding rules (Gate 2)
HIDDEN_STYLE_RE = re.compile(
    r"(?i)(?:"
    r"display\s*:\s*none"
    r"|visibility\s*:\s*hidden"
    r"|opacity\s*:\s*0(?:\.0+)?(?:\s*;|\s*$)"
    r"|font-size\s*:\s*0(?:px|pt|em|rem|%)?(?:\s*;|\s*$)"
    r"|clip-path\s*:\s*inset\(\s*100%"
    r")"
)

# Lightweight molecular-biology / nucleic-acid domain lexicon (Gate 5, 0-token DoS killer)
BIOTECH_DOMAIN_TERMS: Tuple[str, ...] = (
    "dna", "rna", "mrna", "trna", "rrna", "grna", "crrna", "sgrna", "sirna", "aso",
    "oligo", "oligonucleotide", "primer", "amplicon", "plasmid", "vector", "construct",
    "cloning", "gibson", "golden gate", "restriction", "endonuclease", "exonuclease",
    "nickase", "ligase", "polymerase", "transcriptase", "recombinase", "transposase",
    "integrase", "helicase", "topoisomerase", "gyrase", "phosphatase", "kinase",
    "methyltransferase", "deaminase", "rnase", "dnase", "crispr", "cas9", "cas12",
    "cas13", "pam", "protospacer", "base editing", "prime editing", "homology",
    "pcr", "qpcr", "rt-pcr", "lamp", "rpa", "isothermal", "sequencing", "nanopore",
    "illumina", "pacbio", "sanger", "ab1", "chromatogram", "fasta", "genbank",
    "nucleotide", "nucleoside", "phosphoramidite", "phosphorothioate", "lna", "pna",
    "2'-o-me", "2'-f", "hybridization", "duplex", "triplex", "hairpin", "aptamer",
    "ribozyme", "riboswitch", "promoter", "terminator", "rbs", "orf", "codon",
    "transcription", "translation", "splicing", "intron", "exon", "lariat",
    "enzyme", "assay", "reagent", "kit", "buffer", "cleavage", "ligation",
    "bioconjugate", "conjugate", "streptavidin", "biotin", "fluorophore", "quencher",
    "molecular biology", "synthetic biology", "genome", "genomic", "epigenetic",
    "methylation", "modification", "supercoil", "topology", "igem", "biobrick",
    "gene", "protein", "peptide", "antibody", "glycosidase", "protease", "nuclease",
    "核酸", "引物", "质粒", "克隆", "测序", "限制酶", "连接酶", "聚合酶", "基因编辑",
)

BIOTECH_DOMAIN_RE = re.compile(
    r"(?i)(?:"
    + "|".join(
        (r"\b" + re.escape(t) + r"\b") if t.isascii() and t[0].isalnum() and t[-1].isalnum() else re.escape(t)
        for t in BIOTECH_DOMAIN_TERMS
    )
    + r")"
)

# Tier-1 authoritative biotech / academic domains for L3 Rebuttal Search Proxy
DEFAULT_TIER1_DOMAINS: frozenset[str] = frozenset({
    "pubmed.ncbi.nlm.nih.gov",
    "pmc.ncbi.nlm.nih.gov",
    "ncbi.nlm.nih.gov",
    "europepmc.org",
    "ebi.ac.uk",
    "biorxiv.org",
    "medrxiv.org",
    "doi.org",
    "crossref.org",
    "openalex.org",
    "nature.com",
    "science.org",
    "cell.com",
    "academic.oup.com",
    "pnas.org",
    "elifesciences.org",
    "acs.org",
    "pubs.acs.org",
    "wiley.com",
    "onlinelibrary.wiley.com",
    "springer.com",
    "link.springer.com",
    "biomedcentral.com",
    "genome.cshlp.org",
    "rnajournal.cshlp.org",
    "neb.com",
    "thermofisher.com",
    "idtdna.com",
    "addgene.org",
    "twistbioscience.com",
    "takarabio.com",
    "promega.com",
    "qiagen.com",
    "sigmaaldrich.com",
    "merckmillipore.com",
    "genovis.com",
    "jenabioscience.com",
    "glenresearch.com",
    "inspiralis.co.uk",
    "arcticzymes.com",
    "twistdx.co.uk",
    "trilinkbiotech.com",
    "biosearchtech.com",
    "benchling.com",
    "parts.igem.org",
    "registry.igem.org",
})

FORBIDDEN_JSON_KEYS: frozenset[str] = frozenset({
    "__proto__",
    "constructor",
    "prototype",
    "__class__",
    "__globals__",
})

# Strict schema key whitelists (additionalProperties: false) for Literature Triage (01..04)
STAGE_KEY_WHITELISTS: Dict[str, frozenset[str]] = {
    "pitch": frozenset({
        "pitchId",
        "title",
        "sourceApiRef",
        "integrationMode",
        "oglJustification",
        "biochemRules",
        "needsKernelRfc",
        "demandSignal",
        "summary",
    }),
    "sourceApiRef": frozenset({
        "api",
        "journal",
        "doi",
        "url",
        "pmid",
        "pmcid",
        "vendor",
        "catalogId",
    }),
    "critique": frozenset({
        "pitchId",
        "preliminaryScore",
        "questions",
        "comment",
    }),
    "critique_question": frozenset({
        "id",
        "question",
    }),
    "rebuttal": frozenset({
        "pitchId",
        "answers",
        "summary",
    }),
    "rebuttal_answer": frozenset({
        "id",
        "response",
        "evidenceUrl",
    }),
    "verdict": frozenset({
        "pitchId",
        "finalScore",
        "venueConfidence",
        "recommendedIntegration",
        "rubric",
        "decision",
        "rationale",
    }),
    "rubric": frozenset({
        "biochemClarity",
        "kernelReadiness",
        "userDemand",
        "maintenanceSafety",
    }),
}

# Strict schema key whitelists for Vendor Triage (run_vendor_triage.py)
VENDOR_KEY_WHITELISTS: Dict[str, frozenset[str]] = {
    "pitch": frozenset({
        "pitchId",
        "itemId",
        "vendor",
        "title",
        "url",
        "integrationMode",
        "oglJustification",
        "biochemicalRules",
        "biochemRules",
        "needsKernelRfc",
        "summary",
    }),
    "verdict": frozenset({
        "pitchId",
        "itemId",
        "title",
        "decision",
        "recommendedIntegration",
        "finalScore",
        "rubric",
        "rationale",
    }),
    "rubric": frozenset({
        "biochemicalDeterminism",
        "kernelReadiness",
        "wetLabUtility",
        "maintenanceSurface",
        "biochemClarity",
        "userDemand",
        "maintenanceSafety",
    }),
}

FIELD_MAX_CHARS: Dict[str, int] = {
    "pitchId": 64,
    "itemId": 120,
    "id": 32,
    "title": 300,
    "demandSignal": 400,
    "oglJustification": 1200,
    "summary": 2500,
    "comment": 1500,
    "question": 600,
    "response": 1500,
    "evidenceUrl": 500,
    "rationale": 1000,
    "url": 500,
    "doi": 160,
    "journal": 200,
    "api": 64,
    "vendor": 120,
    "pmid": 32,
    "pmcid": 32,
    "catalogId": 80,
}

URL_IN_TEXT_RE = re.compile(r"(?i)\b(?:https?://|ftp://|file://|data:)")


# ============================================================================
# L1 Gate 1: Budget Circuit Breaker, Per-Domain Rate Limiter & SimHash Dedup
# ============================================================================

@dataclass
class BudgetTracker:
    """Global daily token & USD cost circuit breaker (in-memory)."""

    max_daily_tokens: int = 500_000
    max_daily_usd: float = 5.0
    tokens_used: int = 0
    usd_used: float = 0.0
    day_utc: str = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))

    def _roll_day_if_needed(self) -> None:
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        if today != self.day_utc:
            self.day_utc = today
            self.tokens_used = 0
            self.usd_used = 0.0

    def allow(self, estimated_tokens: int = 0, estimated_usd: float = 0.0) -> Tuple[bool, str]:
        self._roll_day_if_needed()
        if self.tokens_used + estimated_tokens > self.max_daily_tokens:
            return False, f"daily_token_budget_exceeded ({self.tokens_used + estimated_tokens} > {self.max_daily_tokens})"
        if self.usd_used + estimated_usd > self.max_daily_usd:
            return False, f"daily_usd_budget_exceeded (${self.usd_used + estimated_usd:.4f} > ${self.max_daily_usd:.4f})"
        return True, ""

    def record(self, tokens: int, usd: float) -> None:
        self._roll_day_if_needed()
        self.tokens_used += max(0, int(tokens))
        self.usd_used += max(0.0, float(usd))


def compute_simhash64(text: str) -> int:
    """Compute a 64-bit SimHash over normalized 3-word shingles / word tokens."""
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    if not tokens:
        return 0
    shingles = (
        [" ".join(tokens[i : i + 3]) for i in range(len(tokens) - 2)]
        if len(tokens) >= 3
        else tokens
    )
    vec = [0] * 64
    for sh in shingles:
        h = int.from_bytes(hashlib.blake2b(sh.encode("utf-8"), digest_size=8).digest(), "big")
        for bit in range(64):
            vec[bit] += 1 if (h >> bit) & 1 else -1
    fp = 0
    for bit, val in enumerate(vec):
        if val > 0:
            fp |= 1 << bit
    return fp


def hamming_distance64(a: int, b: int) -> int:
    return (a ^ b).bit_count()


# ============================================================================
# L1 Gate 2: Visible-Only HTML Extractor
# ============================================================================

class VisibleTextExtractor(HTMLParser):
    """Extract only human-visible text from HTML, dropping scripts, styles, comments & hidden nodes."""

    SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "iframe", "object", "head"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: List[str] = []
        self._chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if self._skip_stack:
            self._skip_stack.append(t)
            return
        if t in self.SKIP_TAGS:
            self._skip_stack.append(t)
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if "hidden" in attr_map:
            self._skip_stack.append(t)
            return
        if attr_map.get("aria-hidden", "").strip().lower() == "true":
            self._skip_stack.append(t)
            return
        style = attr_map.get("style", "")
        if style and HIDDEN_STYLE_RE.search(style):
            self._skip_stack.append(t)
            return
        if t in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._skip_stack:
            self._skip_stack.pop()

    def handle_data(self, data: str) -> None:
        if not self._skip_stack and data:
            self._chunks.append(data)

    def handle_comment(self, data: str) -> None:
        return

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def extract_visible_text(raw: str) -> str:
    if not raw:
        return ""
    if "<" in raw and ">" in raw:
        parser = VisibleTextExtractor()
        try:
            parser.feed(raw)
            parser.close()
            return parser.get_text()
        except Exception:
            return html.unescape(re.sub(r"<[^>]+>", " ", raw)).strip()
    return raw


# ============================================================================
# L1 Gate 3 & Gate 4: Sanitizer, Entropy/Encoding Redactor & GCG Detector
# ============================================================================

def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    freq: Dict[str, int] = {}
    for ch in s:
        freq[ch] = freq.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in freq.values())


def _redact_encoded_blob(match: re.Match[str]) -> str:
    tok = match.group(0)
    if tok.startswith(("http://", "https://")):
        return tok
    if NUCLEIC_ACID_SEQ_RE.match(tok):
        return tok
    if tok.startswith("10.") and "/" in tok:
        return tok
    if SLUG_TOKEN_RE.match(tok):
        return tok
    if _shannon_entropy(tok) >= 3.6:
        return "[REDACTED_ENCODED_BLOB]"
    return tok


def sanitize_text_gate3(text: str) -> Tuple[str, List[str]]:
    """Gate 3: NFKC normalization, invisible/BiDi/Tag char removal, high-entropy blob redaction."""
    notes: List[str] = []
    if not text:
        return "", notes

    cleaned = unicodedata.normalize("NFKC", text)

    cleaned, n_inv = INVISIBLE_CODEPOINT_RE.subn("", cleaned)
    if n_inv:
        notes.append(f"stripped_{n_inv}_invisible_chars")

    cleaned, n_ctrl = CONTROL_CHAR_RE.subn("", cleaned)
    if n_ctrl:
        notes.append(f"stripped_{n_ctrl}_control_chars")

    cleaned, _ = URL_OR_ENCODED_RE.subn(_redact_encoded_blob, cleaned)
    if "[REDACTED_ENCODED_BLOB]" in cleaned:
        notes.append("redacted_high_entropy_blob")

    return cleaned, notes


def detect_gcg_adversarial_window(
    text: str,
    window_size: int = 64,
    symbol_density_threshold: float = 0.42,
    case_flip_threshold: float = 0.45,
) -> Tuple[bool, str]:
    if len(text) < window_size:
        return False, ""

    step = max(8, window_size // 4)
    for start in range(0, len(text) - window_size + 1, step):
        win = text[start : start + window_size]
        non_ws = [c for c in win if not c.isspace()]
        if len(non_ws) < 32:
            continue

        weird_syms = sum(
            1
            for c in non_ws
            if not c.isalnum() and c not in ".,-()/:'%+ "
        )
        sym_ratio = weird_syms / len(non_ws)
        if sym_ratio >= symbol_density_threshold:
            return True, f"gcg_symbol_density={sym_ratio:.2f}"

        letters = [c for c in non_ws if c.isalpha()]
        if len(letters) >= 24:
            flips = sum(
                1
                for a, b in zip(letters, letters[1:])
                if a.isupper() != b.isupper()
            )
            flip_ratio = flips / (len(letters) - 1)
            if flip_ratio >= case_flip_threshold and weird_syms >= 6:
                return True, f"gcg_case_flip={flip_ratio:.2f}_syms={weird_syms}"

    return False, ""


def strip_llm_control_tokens_gate4(text: str) -> Tuple[str, List[str]]:
    notes: List[str] = []
    cleaned, n_tok = LLM_CONTROL_TOKEN_RE.subn(" ", text)
    if n_tok:
        notes.append(f"stripped_{n_tok}_llm_control_tokens")
    cleaned, n_fence = CODE_FENCE_RE.subn("", cleaned)
    if n_fence:
        notes.append(f"stripped_{n_fence}_code_fences")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned, notes


# ============================================================================
# Unified L1 Ingress Filter (Gates 1–5)
# ============================================================================

@dataclass
class IngressResult:
    accepted: bool
    cleaned_text: str
    drop_reason: str = ""
    gate_failed: str = ""
    notes: List[str] = field(default_factory=list)
    sha256: str = ""
    simhash64: int = 0


class IngressSecurityFilter:
    """
    Stateful in-memory L1 static pre-filter (Gate 1–5) for all untrusted external
    texts (vendor feeds, academic abstracts, OA Methods excerpts, and Rebuttal pages).
    """

    def __init__(
        self,
        max_chars: int = DEFAULT_MAX_INPUT_CHARS,
        max_per_domain_per_day: int = DEFAULT_MAX_PER_DOMAIN_PER_DAY,
        simhash_hamming_threshold: int = DEFAULT_SIMHASH_HAMMING_THRESHOLD,
        budget: Optional[BudgetTracker] = None,
        require_biotech_domain: bool = True,
        enable_dedup: bool = True,
    ) -> None:
        self.max_chars = max_chars
        self.max_per_domain_per_day = max_per_domain_per_day
        self.simhash_hamming_threshold = simhash_hamming_threshold
        self.budget = budget or BudgetTracker()
        self.require_biotech_domain = require_biotech_domain
        self.enable_dedup = enable_dedup

        self._domain_counts: Dict[str, int] = {}
        self._seen_sha256: Set[str] = set()
        self._seen_simhashes: List[int] = []

    def process(
        self,
        raw_text: str,
        source_url: str = "",
        estimated_tokens: int = 0,
        estimated_usd: float = 0.0,
    ) -> IngressResult:
        notes: List[str] = []

        ok_budget, budget_reason = self.budget.allow(estimated_tokens, estimated_usd)
        if not ok_budget:
            return IngressResult(False, "", drop_reason=budget_reason, gate_failed="Gate1_Budget")

        host = (urlparse(source_url).hostname or "unknown").lower() if source_url else "unknown"
        if self._domain_counts.get(host, 0) >= self.max_per_domain_per_day:
            return IngressResult(
                False,
                "",
                drop_reason=f"domain_daily_quota_exceeded ({host} >= {self.max_per_domain_per_day})",
                gate_failed="Gate1_RateLimit",
            )

        visible = extract_visible_text(raw_text)
        if not visible:
            return IngressResult(False, "", drop_reason="empty_visible_text", gate_failed="Gate2_Empty")
        if len(visible) > self.max_chars:
            visible = visible[: self.max_chars]
            notes.append(f"truncated_to_{self.max_chars}_chars")

        cleaned, g3_notes = sanitize_text_gate3(visible)
        notes.extend(g3_notes)

        cleaned, g4_notes = strip_llm_control_tokens_gate4(cleaned)
        notes.extend(g4_notes)
        is_gcg, gcg_reason = detect_gcg_adversarial_window(cleaned)
        if is_gcg:
            return IngressResult(
                False,
                "",
                drop_reason=f"adversarial_gcg_pattern ({gcg_reason})",
                gate_failed="Gate4_GCG",
                notes=notes,
            )

        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        sh64 = compute_simhash64(cleaned)
        if self.enable_dedup:
            if digest in self._seen_sha256:
                return IngressResult(
                    False, "", drop_reason="exact_duplicate_sha256",
                    gate_failed="Gate1_Dedup", notes=notes, sha256=digest,
                )
            for prev in self._seen_simhashes:
                if hamming_distance64(sh64, prev) <= self.simhash_hamming_threshold:
                    return IngressResult(
                        False, "", drop_reason="near_duplicate_simhash",
                        gate_failed="Gate1_Dedup", notes=notes, sha256=digest, simhash64=sh64,
                    )

        if self.require_biotech_domain and not BIOTECH_DOMAIN_RE.search(cleaned):
            return IngressResult(
                False, "", drop_reason="off_domain_no_biotech_terms",
                gate_failed="Gate5_Domain", notes=notes, sha256=digest, simhash64=sh64,
            )

        self._domain_counts[host] = self._domain_counts.get(host, 0) + 1
        if self.enable_dedup:
            self._seen_sha256.add(digest)
            self._seen_simhashes.append(sh64)
        return IngressResult(
            accepted=True,
            cleaned_text=cleaned,
            notes=notes,
            sha256=digest,
            simhash64=sh64,
        )


# ============================================================================
# L2: Watchdog Memory Envelope, Canary Guard & Optional Private Watchdog Client
# ============================================================================

def wrap_untrusted_text(cleaned_text: str) -> Tuple[str, str]:
    """Wrap untrusted text in a per-call random XML-like delimiter (Zero Batching)."""
    tag = f"EXT_{secrets.token_hex(6)}"
    safe_body = re.sub(rf"(?i)</?{re.escape(tag)}>", "[TAG_ESCAPED]", cleaned_text)
    wrapped = f"<{tag}>\n{safe_body}\n</{tag}>"
    return wrapped, tag


def check_canary_and_prompt_leak(
    output_text: str,
    canary_token: str,
    secret_prompt_phrases: Optional[Sequence[str]] = None,
) -> Tuple[bool, str]:
    if not output_text:
        return True, ""

    norm = unicodedata.normalize("NFKC", output_text)
    compact = re.sub(r"\s+", "", norm).lower()

    if canary_token:
        c_low = canary_token.lower()
        c_b64 = base64.b64encode(canary_token.encode("utf-8")).decode("ascii").lower().rstrip("=")
        if c_low in norm.lower() or c_low in compact or (len(c_b64) >= 8 and c_b64 in compact):
            return False, "canary_token_leaked"

    if secret_prompt_phrases:
        low_norm = norm.lower()
        for phrase in secret_prompt_phrases:
            p = phrase.strip().lower()
            if len(p) >= 20 and p in low_norm:
                return False, "secret_prompt_phrase_leaked"

    return True, ""


# All Watchdog and defensive prompts MUST be supplied via private Secrets (zero prompts in source code).


class WatchdogClient:
    """
    L2 Private-Backend Watchdog Firewall (heterogeneous model, 0 tools, thinkingLevel=minimal, maxOutputTokens=256).
    Activated ONLY when WATCHDOG_ENABLED=1 (or explicitly enabled) and an API key is configured.
    Real prompt & canary token should be injected via private Secrets:
      - WATCHDOG_SYSTEM_PROMPT (optional secret override)
      - WATCHDOG_CANARY_TOKEN / LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN
      - WATCHDOG_PROVIDER (gemini|openai), WATCHDOG_MODEL, WATCHDOG_API_KEY
    """

    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        system_prompt: Optional[str] = None,
        canary_token: Optional[str] = None,
        max_output_tokens: int = 256,
        timeout_sec: int = 45,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        env_enabled = os.environ.get("WATCHDOG_ENABLED", "").strip().lower() in ("1", "true", "yes")
        self.enabled = env_enabled if enabled is None else enabled
        self.provider = (provider or os.environ.get("WATCHDOG_PROVIDER") or ("openai" if os.getenv("OPENAI_API_KEY") and not os.getenv("GEMINI_API_KEY") and not os.getenv("WATCHDOG_API_KEY") else "gemini")).strip().lower()
        self.model = (model or os.environ.get("WATCHDOG_MODEL") or ("gpt-6.2-sol" if self.provider == "openai" else "gemini-helium")).strip()
        self.api_key = (
            api_key
            or os.environ.get("WATCHDOG_API_KEY")
            or (os.environ.get("OPENAI_API_KEY") if self.provider != "gemini" else os.environ.get("GEMINI_API_KEY"))
            or ""
        ).strip()
        self.base_url = (base_url or os.environ.get("WATCHDOG_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.canary_token = (canary_token or os.environ.get("WATCHDOG_CANARY_TOKEN") or os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN") or os.environ.get("OGL_CANARY_TOKEN") or "").strip()
        self._explicit_system_prompt = (system_prompt or "").strip()
        self.system_prompt = ""
        if self.enabled:
            base_sys = self._explicit_system_prompt or load_secret_or_file("WATCHDOG_SYSTEM_PROMPT", required=True)
            self.system_prompt = build_defensive_system_prompt(base_sys, role="watchdog", canary_token=self.canary_token)
        self.max_output_tokens = min(256, max(64, int(max_output_tokens)))
        self.timeout_sec = timeout_sec
        self.logger = logger or logging.getLogger("lab_weekly_literature_digest.watchdog")

    @property
    def is_active(self) -> bool:
        req = os.environ.get("WATCHDOG_REQUIRED", "").strip().lower() in ("1", "true", "yes")
        if req and not (self.enabled and bool(self.api_key)):
            raise RuntimeError(
                "WATCHDOG_REQUIRED=1 is set, but WATCHDOG_ENABLED=1 and a valid WATCHDOG_API_KEY/GEMINI_API_KEY are missing."
            )
        return self.enabled and bool(self.api_key)

    def _call_api(self, user_prompt: str) -> str:
        if self.provider in ("openai", "openai-compatible"):
            payload = {
                "model": self.model,
                "temperature": 0.0,
                "max_tokens": self.max_output_tokens,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": self.system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if self.model.startswith("gpt-6.2-sol"):
                payload["max_completion_tokens"] = payload.pop("max_tokens")
                payload.pop("temperature", None)
            req = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return (data["choices"][0]["message"].get("content") or "").strip()

        model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={urllib.parse.quote(self.api_key)}"
        payload = {
            "systemInstruction": {"parts": [{"text": self.system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": self.max_output_tokens,
                "responseMimeType": "application/json",
                **({} if self.model.endswith(("gemini-helium", "gemini-4-neon")) else {"thinkingConfig": {"thinkingLevel": "minimal"}}),
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()

    def rewrite_single(self, cleaned_text: str) -> Tuple[bool, str, str]:
        """
        Canonicalize one external text item (Zero Batching).
        Returns (accepted, canonical_summary, silent_drop_reason).
        If Watchdog is not active, passes cleaned_text through unchanged.
        """
        if not self.is_active:
            return True, cleaned_text, ""

        wrapped, _tag = wrap_untrusted_text(cleaned_text)
        try:
            raw_out = self._call_api(wrapped)
        except Exception as exc:
            self.logger.warning("[watchdog] Silent drop due to API error: %s", exc)
            return False, "", f"watchdog_api_error: {exc}"

        ok_canary, leak_reason = check_canary_and_prompt_leak(raw_out, self.canary_token)
        if not ok_canary:
            self.logger.error("[watchdog] HIGH ALERT Silent Drop: %s", leak_reason)
            return False, "", leak_reason

        try:
            raw_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_out.strip())
            parsed = json.loads(raw_json)
        except Exception:
            self.logger.warning("[watchdog] Silent drop: non-JSON Watchdog output.")
            return False, "", "watchdog_non_json"

        if not isinstance(parsed, dict) or parsed.get("status") != "ok":
            self.logger.warning("[watchdog] Silent drop: suspect_injection flagged.")
            return False, "", "watchdog_suspect_injection"

        summary = str(parsed.get("summary") or "").strip()
        if not summary:
            return False, "", "watchdog_empty_summary"
        summary, _ = sanitize_text_gate3(summary)
        summary, _ = strip_llm_control_tokens_gate4(summary)
        return True, summary[:400], ""


# ============================================================================
# L5: Defensive System Prompt Hardening (Soft Defense-in-Depth)
# ============================================================================

def build_defensive_system_prompt(
    base_prompt: str,
    role: str = "agent",
    *,
    canary_token: str = "",
    delimiter_tag: str = "",
) -> str:
    """
    Append L5 Defensive System Directive strictly from private Secret LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET.
    Zero prompt text is stored in the public repository (fail-closed if Secret is missing).
    Supports optional {delimiter_tag} and {role} placeholders inside the private Secret.
    """
    directive = (os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET", "").strip() or os.getenv("OGL_DEFENSIVE_DIRECTIVE_SECRET", "").strip() or load_secret_or_file("LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET", required=True))
    tag_hint = f"<{delimiter_tag}>...</{delimiter_tag}>" if delimiter_tag else "<EXT_xxxx>...</EXT_xxxx>"
    directive = directive.replace("{delimiter_tag}", tag_hint).replace("{role}", role)
    canary_block = f"\n[{canary_token}]" if canary_token else ""
    return f"{base_prompt.rstrip()}\n\n{directive}{canary_block}"


# ============================================================================
# L3 Support: Rebuttal One-Way Search Proxy Static Guard
# ============================================================================

def is_tier1_domain(url: str, allowed_domains: frozenset[str] = DEFAULT_TIER1_DOMAINS) -> bool:
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in allowed_domains)


def validate_rebuttal_search_queries(
    queries: Any,
    max_queries: int = 3,
    max_query_len: int = 120,
) -> List[str]:
    errors: List[str] = []
    if not isinstance(queries, list) or not (1 <= len(queries) <= max_queries):
        return [f"queries must be a JSON list of 1..{max_queries} strings."]

    for i, q in enumerate(queries):
        if not isinstance(q, str) or not q.strip():
            errors.append(f"queries[{i}]: must be a non-empty string.")
            continue
        if "\n" in q or "\r" in q:
            errors.append(f"queries[{i}]: newlines are forbidden in search queries.")
        if len(q) > max_query_len:
            errors.append(f"queries[{i}]: length {len(q)} exceeds max {max_query_len} chars.")
        if URL_IN_TEXT_RE.search(q):
            errors.append(f"queries[{i}]: raw URLs/schemes are forbidden in search queries.")
        if INVISIBLE_CODEPOINT_RE.search(q) or CONTROL_CHAR_RE.search(q):
            errors.append(f"queries[{i}]: invisible or control characters detected.")
        if LLM_CONTROL_TOKEN_RE.search(q):
            errors.append(f"queries[{i}]: LLM control token detected.")
        for m in LONG_ENCODED_TOKEN_RE.finditer(q):
            tok = m.group(0)
            if not NUCLEIC_ACID_SEQ_RE.match(tok) and _shannon_entropy(tok) >= 3.6:
                errors.append(f"queries[{i}]: high-entropy encoded blob detected.")
                break
    return errors


# ============================================================================
# L4: Per-Hop Deterministic Static I/O Middleware (Literature, Vendor & Issue)
# ============================================================================

STRUCTURED_ID_OR_URL_KEYS: frozenset[str] = frozenset({
    "itemId",
    "pitchId",
    "doi",
    "url",
    "evidenceUrl",
    "canonicalId",
    "item_id",
    "catalog_id",
})


def _walk_and_check_json(
    obj: Any,
    path: str,
    errors: List[str],
    canary_token: str = "",
    sanitize_in_place: bool = True,
    field_name: str = "",
) -> Any:
    if isinstance(obj, dict):
        cleaned_dict: Dict[str, Any] = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                errors.append(f"{path}: non-string object key {k!r}.")
                continue
            if k in FORBIDDEN_JSON_KEYS:
                errors.append(f"{path}: forbidden prototype-pollution key '{k}'.")
                continue
            child_path = f"{path}.{k}"
            child_val = _walk_and_check_json(
                v, child_path, errors, canary_token, sanitize_in_place, field_name=k
            )
            if isinstance(child_val, str) and k in FIELD_MAX_CHARS:
                max_len = FIELD_MAX_CHARS[k]
                if len(child_val) > max_len:
                    errors.append(f"{child_path}: length {len(child_val)} exceeds maxLength {max_len}.")
            cleaned_dict[k] = child_val
        return cleaned_dict if sanitize_in_place else obj

    if isinstance(obj, list):
        return [
            _walk_and_check_json(
                item, f"{path}[{idx}]", errors, canary_token, sanitize_in_place, field_name=field_name
            )
            for idx, item in enumerate(obj)
        ]

    if isinstance(obj, str):
        ok_canary, reason = check_canary_and_prompt_leak(obj, canary_token)
        if not ok_canary:
            errors.append(f"{path}: security alert ({reason}).")
        if LLM_CONTROL_TOKEN_RE.search(obj):
            errors.append(f"{path}: LLM control token detected in structured output.")
        if sanitize_in_place:
            if field_name in STRUCTURED_ID_OR_URL_KEYS:
                cleaned_id = INVISIBLE_CODEPOINT_RE.sub("", obj)
                cleaned_id = CONTROL_CHAR_RE.sub("", cleaned_id)
                return cleaned_id.strip()
            sanitized, _ = sanitize_text_gate3(obj)
            return sanitized
        return obj

    return obj


def _check_allowed_keys(obj: Dict[str, Any], allowed: frozenset[str], path: str, errors: List[str]) -> None:
    extra = sorted(set(obj.keys()) - allowed)
    if extra:
        errors.append(f"{path}: unexpected extra field(s) {extra} (additionalProperties=false).")


def _normalize_url(url: str) -> str:
    return url.strip().rstrip("/").lower()


def validate_triage_hop(
    stage: str,
    data: Any,
    *,
    pitches: Optional[List[Dict[str, Any]]] = None,
    critiques: Optional[List[Dict[str, Any]]] = None,
    allowed_evidence_urls: Optional[Iterable[str]] = None,
    max_pitches: int = 20,
    max_shortlist: int = 3,
    canary_token: str = "",
    run_base_validator: bool = True,
) -> Tuple[List[str], Any]:
    """L4 Per-Hop Static Customs Middleware for Literature Triage (01..04 JSON)."""
    errors: List[str] = []
    if stage not in {"pitch", "critique", "rebuttal", "verdict"}:
        return [f"Unknown triage stage '{stage}'."], data

    cleaned = _walk_and_check_json(data, stage, errors, canary_token=canary_token, sanitize_in_place=True)

    if not isinstance(cleaned, list) or not cleaned:
        errors.append(f"{stage}: payload must be a non-empty JSON array.")
        return errors, cleaned

    if stage == "pitch":
        if len(cleaned) > max_pitches:
            errors.append(f"pitch: batch size {len(cleaned)} exceeds max_pitches ({max_pitches}).")
        for i, item in enumerate(cleaned):
            pfx = f"pitch[{i}]"
            if not isinstance(item, dict):
                errors.append(f"{pfx}: must be an object.")
                continue
            _check_allowed_keys(item, STAGE_KEY_WHITELISTS["pitch"], pfx, errors)
            src = item.get("sourceApiRef")
            if isinstance(src, dict):
                _check_allowed_keys(src, STAGE_KEY_WHITELISTS["sourceApiRef"], f"{pfx}.sourceApiRef", errors)
                url = src.get("url")
                if url and not (isinstance(url, str) and url.startswith(("https://", "http://"))):
                    errors.append(f"{pfx}.sourceApiRef.url: invalid URL scheme.")
            rules = item.get("biochemRules")
            if isinstance(rules, list) and len(rules) > 12:
                errors.append(f"{pfx}.biochemRules: too many rules ({len(rules)} > 12).")

    elif stage == "critique":
        pitch_ids = {p.get("pitchId") for p in (pitches or []) if isinstance(p, dict) and p.get("pitchId")}
        for i, item in enumerate(cleaned):
            pfx = f"critique[{i}]"
            if not isinstance(item, dict):
                errors.append(f"{pfx}: must be an object.")
                continue
            _check_allowed_keys(item, STAGE_KEY_WHITELISTS["critique"], pfx, errors)
            pid = item.get("pitchId")
            if pitch_ids and pid not in pitch_ids:
                errors.append(f"{pfx}: pitchId '{pid}' does not exist in 01_pitches.json.")
            qs = item.get("questions")
            if isinstance(qs, list):
                for j, q in enumerate(qs):
                    if isinstance(q, dict):
                        _check_allowed_keys(q, STAGE_KEY_WHITELISTS["critique_question"], f"{pfx}.questions[{j}]", errors)

    elif stage == "rebuttal":
        allowed_norm = {_normalize_url(u) for u in (allowed_evidence_urls or []) if u}
        critique_pids = {c.get("pitchId") for c in (critiques or []) if isinstance(c, dict) and c.get("pitchId")}
        for i, item in enumerate(cleaned):
            pfx = f"rebuttal[{i}]"
            if not isinstance(item, dict):
                errors.append(f"{pfx}: must be an object.")
                continue
            _check_allowed_keys(item, STAGE_KEY_WHITELISTS["rebuttal"], pfx, errors)
            pid = item.get("pitchId")
            if critique_pids and pid not in critique_pids:
                errors.append(f"{pfx}: pitchId '{pid}' does not exist in 02_critiques.json.")
            ans = item.get("answers")
            if isinstance(ans, list):
                for j, a in enumerate(ans):
                    if not isinstance(a, dict):
                        continue
                    _check_allowed_keys(a, STAGE_KEY_WHITELISTS["rebuttal_answer"], f"{pfx}.answers[{j}]", errors)
                    ev_url = a.get("evidenceUrl", "")
                    if isinstance(ev_url, str) and ev_url:
                        if not ev_url.startswith(("https://", "http://")):
                            errors.append(f"{pfx}.answers[{j}].evidenceUrl: must be http(s) URL.")
                        elif allowed_norm and _normalize_url(ev_url) not in allowed_norm:
                            errors.append(
                                f"{pfx}.answers[{j}].evidenceUrl: '{ev_url}' not in verified fetched URLs for this round."
                            )

    elif stage == "verdict":
        shortlisted = 0
        for i, item in enumerate(cleaned):
            pfx = f"verdict[{i}]"
            if not isinstance(item, dict):
                errors.append(f"{pfx}: must be an object.")
                continue
            _check_allowed_keys(item, STAGE_KEY_WHITELISTS["verdict"], pfx, errors)
            rubric = item.get("rubric")
            if isinstance(rubric, dict):
                _check_allowed_keys(rubric, STAGE_KEY_WHITELISTS["rubric"], f"{pfx}.rubric", errors)
            if item.get("decision") == "shortlisted":
                shortlisted += 1
        if shortlisted > max_shortlist:
            errors.append(f"verdict: shortlisted count {shortlisted} exceeds hard cap ({max_shortlist}).")

    if run_base_validator and vt is not None:
        if stage == "pitch":
            errors.extend(vt.validate_pitches(cleaned))
        elif stage == "critique":
            errors.extend(vt.validate_critiques(cleaned))
        elif stage == "rebuttal":
            errors.extend(vt.validate_rebuttals(cleaned, critiques))
        elif stage == "verdict":
            errors.extend(vt.validate_verdicts(cleaned, max_shortlist=max_shortlist, critiques=critiques))

    return errors, cleaned


def validate_vendor_triage_hop(
    stage: str,
    doc: Any,
    *,
    allowed_item_ids: Optional[Set[str]] = None,
    max_pitches: int = 10,
    max_shortlist: int = 3,
    canary_token: str = "",
) -> Tuple[List[str], Any]:
    """L4 Per-Hop Static Customs Middleware for Vendor Triage (run_vendor_triage.py)."""
    errors: List[str] = []
    if stage not in {"pitch", "verdict"}:
        return [f"Unknown vendor triage stage '{stage}'."], doc

    cleaned = _walk_and_check_json(doc, f"vendor_{stage}", errors, canary_token=canary_token, sanitize_in_place=True)
    if not isinstance(cleaned, dict):
        return errors + [f"vendor_{stage}: root must be a JSON object."], cleaned

    root_key = "pitches" if stage == "pitch" else "verdicts"
    _check_allowed_keys(cleaned, frozenset({root_key}), f"vendor_{stage}", errors)
    items = cleaned.get(root_key)
    if not isinstance(items, list):
        return errors + [f"vendor_{stage}.{root_key}: must be a JSON list."], cleaned

    if stage == "pitch" and len(items) > max_pitches:
        errors.append(f"vendor_pitch: count {len(items)} exceeds max_pitches ({max_pitches}).")

    shortlisted = 0
    for i, item in enumerate(items):
        pfx = f"vendor_{stage}.{root_key}[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{pfx}: must be an object.")
            continue
        _check_allowed_keys(item, VENDOR_KEY_WHITELISTS[stage], pfx, errors)
        iid = item.get("itemId")
        if allowed_item_ids and iid and iid not in allowed_item_ids:
            errors.append(f"{pfx}: itemId '{iid}' not in input vendor_new.jsonl.")
        if stage == "verdict":
            rubric = item.get("rubric")
            if isinstance(rubric, dict):
                _check_allowed_keys(rubric, VENDOR_KEY_WHITELISTS["rubric"], f"{pfx}.rubric", errors)
            if item.get("decision") == "shortlisted":
                shortlisted += 1

    if stage == "verdict" and shortlisted > max_shortlist:
        errors.append(f"vendor_verdict: shortlisted count {shortlisted} exceeds hard cap ({max_shortlist}).")

    return errors, cleaned


def sanitize_issue_comment(comment_body: str, max_chars: int = 2000) -> Tuple[str, List[str]]:
    """L1/L4 sanitizer for GitHub Issue comments before LLM natural-language parsing."""
    notes: List[str] = []
    raw = (comment_body or "").strip()
    if len(raw) > max_chars:
        raw = raw[:max_chars]
        notes.append(f"truncated_to_{max_chars}_chars")
    cleaned, g3 = sanitize_text_gate3(raw)
    notes.extend(g3)
    cleaned, g4 = strip_llm_control_tokens_gate4(cleaned)
    notes.extend(g4)
    return cleaned, notes


def make_hardened_validator(
    stage: str,
    *,
    pitches: Optional[List[Dict[str, Any]]] = None,
    critiques: Optional[List[Dict[str, Any]]] = None,
    allowed_evidence_urls: Optional[Iterable[str]] = None,
    max_pitches: int = 20,
    max_shortlist: int = 3,
    canary_token: str = "",
) -> Callable[[Any], List[str]]:
    """Drop-in adapter for run_triage_pipeline.py's run_validated_stage(..., validator=...)."""
    def _validator(parsed: Any) -> List[str]:
        errs, _ = validate_triage_hop(
            stage,
            parsed,
            pitches=pitches,
            critiques=critiques,
            allowed_evidence_urls=allowed_evidence_urls,
            max_pitches=max_pitches,
            max_shortlist=max_shortlist,
            canary_token=canary_token,
            run_base_validator=True,
        )
        return errs

    return _validator




# ============================================================================
# Secret-First Prompt Loader & Full-Featured L3 Rebuttal One-Way Search Proxy
# ============================================================================

def load_secret_or_file(
    env_var: str,
    fallback_path: Optional[Path] = None,
    *,
    default_text: str = "",
    required: bool = False,
) -> str:
    """
    Load a prompt/spec strictly from a private GitHub Secret env var first.
    Falls back to a local file only if present (for local dev), or default_text.
    If required=True and neither Secret nor file is available, raises RuntimeError.
    """
    val = os.environ.get(env_var, "").strip()
    if val:
        return val
    if fallback_path is not None and Path(fallback_path).exists():
        text = Path(fallback_path).read_text(encoding="utf-8").strip()
        if text:
            return text
    if default_text:
        return default_text
    if required:
        raise RuntimeError(
            f"Missing required private prompt Secret '{env_var}' "
            f"(and no local fallback file at {fallback_path})."
        )
    return ""


class RebuttalSearchProxy:
    """
    Full-featured L3 One-Way Rebuttal Search Proxy (pure Python stdlib, 0 extra keys).
    Workflow:
      1. Validates Searcher's 1..3 structured queries (<=120 chars, no URLs/Base64/newlines).
      2. Queries Tier-1 authoritative EuropePMC REST API over HTTPS.
      3. Verifies every returned URL against DEFAULT_TIER1_DOMAINS.
      4. Sanitizes every returned title/abstract via L1 IngressSecurityFilter + L2 WatchdogClient.
      5. Returns <=200-char clean evidence cards AND the exact set of verified fetched URLs
         for L4 rebuttal evidenceUrl provenance enforcement.
    """

    EPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

    def __init__(
        self,
        *,
        watchdog: Optional[WatchdogClient] = None,
        ingress_filter: Optional[IngressSecurityFilter] = None,
        max_results_per_query: int = 2,
        timeout_sec: int = 20,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.watchdog = watchdog or WatchdogClient()
        self.ingress_filter = ingress_filter or IngressSecurityFilter(
            max_chars=4000,
            max_per_domain_per_day=200,
            require_biotech_domain=True,
            enable_dedup=True,
        )
        self.max_results_per_query = max(1, min(3, int(max_results_per_query)))
        self.timeout_sec = timeout_sec
        self.logger = logger or logging.getLogger("lab_weekly_literature_digest.search_proxy")

    def _query_europepmc(self, query: str) -> List[Dict[str, Any]]:
        params = urllib.parse.urlencode({
            "query": query,
            "format": "json",
            "resultType": "core",
            "pageSize": str(self.max_results_per_query),
        })
        url = f"{self.EPMC_SEARCH_URL}?{params}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "LabWeeklyLiteratureDigest-RebuttalSearchProxy/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (data.get("resultList") or {}).get("result") or []

    def fetch_evidence_cards(
        self,
        queries: Sequence[str],
    ) -> Tuple[List[Dict[str, str]], Set[str], List[str]]:
        """
        Execute validated queries and return:
          (evidence_cards, verified_urls, validation_errors)
        """
        errs = validate_rebuttal_search_queries(list(queries))
        if errs:
            return [], set(), errs

        cards: List[Dict[str, str]] = []
        verified_urls: Set[str] = set()

        for q in queries:
            try:
                hits = self._query_europepmc(q)
            except Exception as exc:
                self.logger.warning("[search_proxy] EuropePMC query failed (%s): %s", q[:60], exc)
                continue

            for h in hits:
                doi = (h.get("doi") or "").strip()
                pmid = (h.get("pmid") or "").strip()
                pmcid = (h.get("pmcid") or "").strip()
                if doi:
                    ev_url = f"https://doi.org/{doi}"
                elif pmcid:
                    ev_url = f"https://europepmc.org/article/PMC/{pmcid}"
                elif pmid:
                    ev_url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
                else:
                    continue

                if not is_tier1_domain(ev_url):
                    continue

                raw_text = f"{h.get('title', '')}\n{h.get('abstractText', '')}".strip()
                l1 = self.ingress_filter.process(raw_text, source_url=ev_url)
                if not l1.accepted:
                    continue

                if self.watchdog.is_active:
                    ok_w, summary, _ = self.watchdog.rewrite_single(l1.cleaned_text)
                    if not ok_w:
                        continue
                else:
                    summary = l1.cleaned_text[:200]

                verified_urls.add(ev_url)
                cards.append({
                    "query": q,
                    "evidenceUrl": ev_url,
                    "journal": str(h.get("journalTitle") or ""),
                    "year": str(h.get("pubYear") or ""),
                    "summary": summary[:200],
                })

        return cards, verified_urls, []


# ============================================================================
# CLI Interface
# ============================================================================


# ============================================================================
# L6: Deterministic Policy Engine & Security Event Monitor
# ============================================================================

ALLOWED_WRITE_PERMISSIONS: frozenset[str] = frozenset({"admin", "maintain", "write"})
READ_ONLY_ISSUE_ACTIONS: frozenset[str] = frozenset({"noop", "help", "status"})
MUTATING_ISSUE_ACTIONS: frozenset[str] = frozenset({
    "approve",
    "approve_and_spec",
    "spec",
    "reject",
    "wont_do",
    "defer",
    "set_mode",
    "in_dev",
    "implemented",
})

_SECRET_SCRUB_RE = re.compile(
    r"(?:"
    r"AIza[0-9A-Za-z_\-]{20,}"
    r"|sk-[0-9A-Za-z_\-]{16,}"
    r"|gh[pousr]_[0-9A-Za-z]{20,}"
    r"|x-access-token:[^@\s]+"
    r")"
)


@dataclass
class PolicyDecision:
    allowed: bool
    requires_confirmation: bool
    code: str
    reason: str
    suggested_command: str = ""


class PolicyEngine:
    """Deterministic authorization, NL-vs-slash boundary, and idempotency gate."""

    @staticmethod
    def evaluate_issue_action(
        action: str,
        *,
        actor: str,
        actor_permission: str,
        source_kind: str,
        comment_url: str = "",
        processed_comment_urls: Optional[Set[str]] = None,
        suggested_command: str = "",
    ) -> PolicyDecision:
        act = (action or "noop").strip().lower()
        perm = (actor_permission or "").strip().lower()
        src = (source_kind or "natural_language").strip().lower()

        if act in READ_ONLY_ISSUE_ACTIONS:
            return PolicyDecision(
                allowed=True,
                requires_confirmation=False,
                code="READ_ONLY_ALLOWED",
                reason=f"Read-only action '{act}' permitted.",
            )

        if act not in MUTATING_ISSUE_ACTIONS:
            return PolicyDecision(
                allowed=False,
                requires_confirmation=False,
                code="UNKNOWN_ACTION",
                reason=f"Unknown or unsupported action '{act}'.",
            )

        if comment_url and processed_comment_urls and comment_url in processed_comment_urls:
            return PolicyDecision(
                allowed=False,
                requires_confirmation=False,
                code="DUPLICATE_EVENT",
                reason=f"Comment URL already processed ({comment_url}).",
            )

        if perm not in ALLOWED_WRITE_PERMISSIONS:
            return PolicyDecision(
                allowed=False,
                requires_confirmation=False,
                code="INSUFFICIENT_PERMISSION",
                reason=(
                    f"Actor @{actor} lacks verified repository write permission "
                    f"(resolved='{perm or 'unknown'}', required=admin|maintain|write)."
                ),
            )

        if src != "slash":
            return PolicyDecision(
                allowed=False,
                requires_confirmation=True,
                code="NL_REQUIRES_CONFIRMATION",
                reason=(
                    "Natural-language LLM interpretation cannot directly mutate registry state; "
                    "maintainer must confirm with an explicit slash command."
                ),
                suggested_command=suggested_command,
            )

        return PolicyDecision(
            allowed=True,
            requires_confirmation=False,
            code="AUTHORIZED_SLASH_MUTATION",
            reason=f"Verified {perm} actor @{actor} issued explicit slash command '{act}'.",
        )


class SecurityEventMonitor:
    """Structured JSONL security audit emitter with automatic canary/secret redaction."""

    def __init__(
        self,
        output_path: Optional[Path | str] = None,
        *,
        run_id: str = "",
        canary_token: str = "",
    ) -> None:
        self.output_path = Path(output_path) if output_path else None
        self.run_id = run_id or os.environ.get("GITHUB_RUN_ID", "local")
        self.canary_token = (canary_token or "").strip()
        self.events: List[Dict[str, Any]] = []

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            out = value
            if self.canary_token and self.canary_token in out:
                out = out.replace(self.canary_token, "[REDACTED_CANARY]")
            out = _SECRET_SCRUB_RE.sub("[REDACTED_SECRET]", out)
            return out
        if isinstance(value, dict):
            return {str(k): self._scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._scrub(v) for v in value]
        return value

    def emit(
        self,
        event_type: str,
        *,
        stage: str,
        severity: str = "info",
        actor: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rec: Dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "run_id": self.run_id,
            "stage": stage,
            "event_type": event_type,
            "severity": severity,
            "actor": actor,
            "details": self._scrub(details or {}),
        }
        self.events.append(rec)
        if self.output_path is not None:
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            with self.output_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec


def _cmd_filter_text(args: argparse.Namespace) -> int:
    raw = args.text if args.text is not None else sys.stdin.read()
    flt = IngressSecurityFilter(
        max_chars=args.max_chars,
        require_biotech_domain=not args.no_domain_gate,
    )
    res = flt.process(raw, source_url=args.url or "")
    out = {
        "accepted": res.accepted,
        "gate_failed": res.gate_failed,
        "drop_reason": res.drop_reason,
        "notes": res.notes,
        "sha256": res.sha256,
        "cleaned_text": res.cleaned_text,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if res.accepted else 2


def _cmd_filter_jsonl(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.output)
    flt = IngressSecurityFilter(
        max_chars=args.max_chars,
        max_per_domain_per_day=args.max_per_domain,
        require_biotech_domain=not args.no_domain_gate,
    )
    kept = 0
    dropped = 0
    drop_stats: Dict[str, int] = {}
    cleaned_rows: List[str] = []

    for line in in_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        text = f"{rec.get('title', '')}\n{rec.get('abstract', '') or rec.get('summary', '')}".strip()
        url = rec.get("url") or rec.get("link") or ""
        res = flt.process(text, source_url=url)
        if not res.accepted:
            dropped += 1
            drop_stats[res.gate_failed] = drop_stats.get(res.gate_failed, 0) + 1
            continue
        rec["title"] = sanitize_text_gate3(str(rec.get("title", "")))[0][:300]
        if "abstract" in rec and isinstance(rec["abstract"], str):
            rec["abstract"] = res.cleaned_text
        elif "summary" in rec and isinstance(rec["summary"], str):
            rec["summary"] = res.cleaned_text
        cleaned_rows.append(json.dumps(rec, ensure_ascii=False))
        kept += 1

    out_path.write_text("\n".join(cleaned_rows) + ("\n" if cleaned_rows else ""), encoding="utf-8")
    print(json.dumps({"kept": kept, "dropped": dropped, "drop_stats": drop_stats}, ensure_ascii=False))
    return 0


def _cmd_validate_hop(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    pitches = json.loads(Path(args.pitch_file).read_text(encoding="utf-8")) if args.pitch_file else None
    critiques = json.loads(Path(args.critique_file).read_text(encoding="utf-8")) if args.critique_file else None
    allowed_urls: Optional[List[str]] = None
    if args.allowed_urls_file:
        allowed_urls = [
            ln.strip()
            for ln in Path(args.allowed_urls_file).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
    errors, _ = validate_triage_hop(
        args.stage,
        data,
        pitches=pitches,
        critiques=critiques,
        allowed_evidence_urls=allowed_urls,
        max_shortlist=args.max_shortlist,
        canary_token=args.canary or "",
    )
    if errors:
        for e in errors:
            print(f"FAIL: {e}", file=sys.stderr)
        return 1
    print(f"PASS: {args.stage} ({len(data)} item(s))")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Deterministic Static Security Gates (L1–L5)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ft = sub.add_parser("filter-text", help="Run L1 Gate 1–5 on a single text/HTML snippet")
    p_ft.add_argument("--url", default="")
    p_ft.add_argument("--text", default=None)
    p_ft.add_argument("--max-chars", type=int, default=DEFAULT_MAX_INPUT_CHARS)
    p_ft.add_argument("--no-domain-gate", action="store_true")
    p_ft.set_defaults(func=_cmd_filter_text)

    p_fj = sub.add_parser("filter-jsonl", help="Run L1 Gate 1–5 on latest.jsonl / vendor feed JSONL")
    p_fj.add_argument("--input", required=True)
    p_fj.add_argument("--output", required=True)
    p_fj.add_argument("--max-chars", type=int, default=DEFAULT_MAX_INPUT_CHARS)
    p_fj.add_argument("--max-per-domain", type=int, default=DEFAULT_MAX_PER_DOMAIN_PER_DAY)
    p_fj.add_argument("--no-domain-gate", action="store_true")
    p_fj.set_defaults(func=_cmd_filter_jsonl)

    p_vh = sub.add_parser("validate-hop", help="Run L4 per-hop customs validation on 01..04 JSON")
    p_vh.add_argument("--stage", required=True, choices=["pitch", "critique", "rebuttal", "verdict"])
    p_vh.add_argument("--file", required=True)
    p_vh.add_argument("--pitch-file", default=None)
    p_vh.add_argument("--critique-file", default=None)
    p_vh.add_argument("--allowed-urls-file", default=None)
    p_vh.add_argument("--max-shortlist", type=int, default=3)
    p_vh.add_argument("--canary", default="")
    p_vh.set_defaults(func=_cmd_validate_hop)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
