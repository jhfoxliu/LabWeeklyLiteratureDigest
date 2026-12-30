#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest — Schema & Word-Cap Validator + Markdown/HTML Report Renderer (0 LLM Tokens)

Purpose:
1. Deterministic hard-gate validation between Searcher and Auditor stages:
   - pitch    (01_pitches.json)   : summary <= 300 English words
   - critique (02_critiques.json) : preliminaryScore (1..5), comment + questions <= 150 English words, 1..3 questions (Q1..Q3)
   - rebuttal (03_rebuttals.json) : summary + answers <= 200 English words, 1-to-1 answers for Q1..Q3
   - verdict  (04_verdict.json)   : finalScore (1..5), venueConfidence (1..5), 4-dim rubric (1..5),
                                    rationale <= 100 English words, must_read <= max_must_read
2. --render-digest: deterministically renders validated 01..04 JSON into digest.md (for GitHub Issues)
   and a self-contained interactive digest.html report (0 LLM tokens).

Examples:
  python3 validate_digest.py --stage pitch --file digests/01_pitches.json
  python3 validate_digest.py --stage critique --file digests/02_critiques.json
  python3 validate_digest.py --stage rebuttal --file digests/03_rebuttals.json --critique-file digests/02_critiques.json
  python3 validate_digest.py --stage verdict --file digests/04_verdict.json --critique-file digests/02_critiques.json --max-must-read 5
  python3 validate_digest.py --render-digest --triage-dir digests/2026-W52 --output digests/2026-W52/digest.md
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
from pathlib import Path

if __package__:
    from .review_inputs import report_order
else:
    from review_inputs import report_order
from typing import Any, Dict, List, Optional, Sequence

WORD_RE = re.compile(r"[A-Za-z0-9]+(?:[-'/][A-Za-z0-9]+)*")

WORD_LIMITS = {
    "pitch": 300,
    "critique": 150,
    "rebuttal": 200,
    "verdict": 100,
}

VALID_DECISIONS = {"must_read", "recommended", "skim", "skip"}
VALID_CATEGORIES = {"core_research", "methods_tool", "concept_advance", "adjacent_field"}
RUBRIC_KEYS = ("novelty", "rigor", "labRelevance", "actionability")


def count_english_words(text: str) -> int:
    if not text or not isinstance(text, str):
        return 0
    return len(WORD_RE.findall(text))


def is_valid_score_1_to_5(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and (1 <= val <= 5)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def validate_pitches(data: Any) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, list) or not data:
        return ["01_pitches.json must be a non-empty JSON array of PitchPacket objects."]

    seen_ids = set()
    seen_cids = set()
    for i, item in enumerate(data):
        pfx = f"pitches[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{pfx}: must be an object.")
            continue
        pid = item.get("pitchId")
        if not pid or not isinstance(pid, str):
            errors.append(f"{pfx}: missing string 'pitchId'.")
        elif pid in seen_ids:
            errors.append(f"{pfx}: duplicate pitchId '{pid}'.")
        else:
            seen_ids.add(pid)

        cid = item.get("candidateId")
        if cid is not None:
            if not isinstance(cid, str) or not cid.strip():
                errors.append(f"{pfx} ({pid}): 'candidateId' must be a non-empty string when provided.")
            elif cid in seen_cids:
                errors.append(f"{pfx} ({pid}): duplicate candidateId '{cid}' (same paper nominated more than once).")
            else:
                seen_cids.add(cid)

        for req in ("title", "significance", "labRelevance", "summary"):
            if not item.get(req) or not isinstance(item.get(req), str):
                errors.append(f"{pfx}: missing non-empty string '{req}'.")

        cat = item.get("category")
        if cat not in VALID_CATEGORIES:
            errors.append(
                f"{pfx} ({pid}): 'category' must be one of {sorted(VALID_CATEGORIES)} (got {cat!r})."
            )

        src = item.get("sourceApiRef")
        if not isinstance(src, dict) or not (src.get("doi") or src.get("url")):
            errors.append(f"{pfx}: 'sourceApiRef' must be an object with 'doi' or 'url'.")

        takeaways = item.get("keyTakeaways")
        if not isinstance(takeaways, list) or not takeaways:
            errors.append(f"{pfx}: 'keyTakeaways' must be a non-empty list of strings.")

        wc = count_english_words(item.get("summary", ""))
        if wc > WORD_LIMITS["pitch"]:
            errors.append(f"{pfx} ({pid}): summary is {wc} words (limit: <= {WORD_LIMITS['pitch']} words).")
    return errors


def validate_critiques(data: Any, pitches: Optional[Any] = None) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, list) or not data:
        return ["02_critiques.json must be a non-empty JSON array of PitchCritique objects."]

    seen_pids = set()
    for i, item in enumerate(data):
        pfx = f"critiques[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{pfx}: must be an object.")
            continue
        pid = item.get("pitchId")
        if not pid or not isinstance(pid, str):
            errors.append(f"{pfx}: missing string 'pitchId'.")
        elif pid in seen_pids:
            errors.append(f"{pfx}: duplicate pitchId '{pid}'.")
        else:
            seen_pids.add(pid)

        pscore = item.get("preliminaryScore")
        if not is_valid_score_1_to_5(pscore):
            errors.append(
                f"{pfx} ({pid}): 'preliminaryScore' must be an integer 1..5 (got {pscore!r})."
            )

        qs = item.get("questions")
        if not isinstance(qs, list) or not (1 <= len(qs) <= 3):
            errors.append(f"{pfx} ({pid}): 'questions' must contain 1 to 3 critical questions.")
        else:
            q_ids = []
            for j, q in enumerate(qs):
                if not isinstance(q, dict) or not q.get("id") or not q.get("question"):
                    errors.append(f"{pfx}.questions[{j}]: must have 'id' and 'question'.")
                else:
                    q_ids.append(q["id"])
            if len(set(q_ids)) != len(q_ids):
                errors.append(f"{pfx} ({pid}): duplicate question IDs {q_ids}.")

        comment = item.get("comment", "")
        total_text = comment + " " + " ".join(
            q.get("question", "") for q in (qs if isinstance(qs, list) else []) if isinstance(q, dict)
        )
        wc = count_english_words(total_text)
        if wc > WORD_LIMITS["critique"]:
            errors.append(
                f"{pfx} ({pid}): critique (comment + questions) is {wc} words (limit: <= {WORD_LIMITS['critique']} words)."
            )

    if isinstance(pitches, list):
        pitch_pids = {p.get("pitchId") for p in pitches if isinstance(p, dict) and p.get("pitchId")}
        missing_c = pitch_pids - seen_pids
        extra_c = seen_pids - pitch_pids
        if missing_c:
            errors.append(f"Missing critiques for pitched pitchIds: {sorted(missing_c)}.")
        if extra_c:
            errors.append(f"Extra critiques for unknown pitchIds: {sorted(extra_c)}.")
    return errors


def validate_rebuttals(data: Any, critiques: Optional[Any] = None) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, list) or not data:
        return ["03_rebuttals.json must be a non-empty JSON array of PitchRebuttal objects."]

    critique_qmap: Dict[str, set] = {}
    if isinstance(critiques, list):
        for c in critiques:
            if isinstance(c, dict) and c.get("pitchId") and isinstance(c.get("questions"), list):
                critique_qmap[c["pitchId"]] = {
                    q.get("id") for q in c["questions"] if isinstance(q, dict) and q.get("id")
                }

    seen_pids = set()
    for i, item in enumerate(data):
        pfx = f"rebuttals[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{pfx}: must be an object.")
            continue
        pid = item.get("pitchId")
        if not pid or not isinstance(pid, str):
            errors.append(f"{pfx}: missing string 'pitchId'.")
        elif pid in seen_pids:
            errors.append(f"{pfx}: duplicate rebuttal for pitchId '{pid}' (max 1 rebuttal round allowed).")
        else:
            seen_pids.add(pid)

        ans = item.get("answers")
        if not isinstance(ans, list) or not ans:
            errors.append(f"{pfx} ({pid}): 'answers' must be a non-empty list.")
            continue

        ans_ids = set()
        for j, a in enumerate(ans):
            if not isinstance(a, dict) or not a.get("id") or not a.get("response"):
                errors.append(f"{pfx}.answers[{j}]: must have 'id' and 'response'.")
                continue
            if not a.get("evidenceUrl"):
                errors.append(f"{pfx}.answers[{j}] ({a.get('id')}): missing 'evidenceUrl' or source reference.")
            aid = a["id"]
            if aid in ans_ids:
                errors.append(f"{pfx}.answers[{j}] ({aid}): duplicate answer ID '{aid}'.")
            else:
                ans_ids.add(aid)

        if pid in critique_qmap:
            missing_q = critique_qmap[pid] - ans_ids
            extra_q = ans_ids - critique_qmap[pid]
            if missing_q:
                errors.append(f"{pfx} ({pid}): missing answers for critique IDs {sorted(missing_q)}.")
            if extra_q:
                errors.append(f"{pfx} ({pid}): unexpected answers for unknown critique IDs {sorted(extra_q)}.")

        total_text = (item.get("summary") or "") + " " + " ".join(
            a.get("response", "") for a in ans if isinstance(a, dict)
        )
        wc = count_english_words(total_text)
        if wc > WORD_LIMITS["rebuttal"]:
            errors.append(
                f"{pfx} ({pid}): rebuttal (summary + answers) is {wc} words (limit: <= {WORD_LIMITS['rebuttal']} words)."
            )

    if critique_qmap:
        critique_pids = set(critique_qmap.keys())
        missing_r = critique_pids - seen_pids
        extra_r = seen_pids - critique_pids
        if missing_r:
            errors.append(f"Missing rebuttals for critiqued pitchIds: {sorted(missing_r)}.")
        if extra_r:
            errors.append(f"Extra rebuttals for unknown pitchIds: {sorted(extra_r)}.")
    return errors


def validate_verdicts(data: Any, max_shortlist: int = 5, critiques: Optional[Any] = None) -> List[str]:
    errors: List[str] = []
    if not isinstance(data, list) or not data:
        return ["04_verdict.json must be a non-empty JSON array of DigestVerdict objects."]

    critique_pids = set()
    if isinstance(critiques, list):
        critique_pids = {c.get("pitchId") for c in critiques if isinstance(c, dict) and c.get("pitchId")}

    seen_pids = set()
    must_read_count = 0
    for i, item in enumerate(data):
        pfx = f"verdicts[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{pfx}: must be an object.")
            continue
        pid = item.get("pitchId")
        if not pid or not isinstance(pid, str):
            errors.append(f"{pfx}: missing string 'pitchId'.")
        elif pid in seen_pids:
            errors.append(f"{pfx}: duplicate pitchId '{pid}'.")
        else:
            seen_pids.add(pid)

        fscore = item.get("finalScore")
        if not is_valid_score_1_to_5(fscore):
            errors.append(
                f"{pfx} ({pid}): 'finalScore' must be an integer 1..5 (got {fscore!r})."
            )

        vconf = item.get("venueConfidence")
        if not is_valid_score_1_to_5(vconf):
            errors.append(
                f"{pfx} ({pid}): 'venueConfidence' must be an integer 1..5 (got {vconf!r})."
            )

        decision = item.get("decision")
        if decision not in VALID_DECISIONS:
            errors.append(f"{pfx} ({pid}): invalid decision '{decision}' (allowed: {sorted(VALID_DECISIONS)}).")
        if decision == "must_read":
            must_read_count += 1

        rubric = item.get("rubric")
        if not isinstance(rubric, dict):
            errors.append(f"{pfx} ({pid}): missing 'rubric' object.")
        else:
            for k in RUBRIC_KEYS:
                val = rubric.get(k)
                if not is_valid_score_1_to_5(val):
                    errors.append(f"{pfx} ({pid}): rubric.{k} must be an integer 1..5 (got {val!r}).")

        rationale = item.get("rationale", "")
        if not rationale or not isinstance(rationale, str):
            errors.append(f"{pfx} ({pid}): missing string 'rationale'.")
        else:
            wc = count_english_words(rationale)
            if wc > WORD_LIMITS["verdict"]:
                errors.append(
                    f"{pfx} ({pid}): rationale is {wc} words (limit: <= {WORD_LIMITS['verdict']} words)."
                )

    if critique_pids:
        missing_v = critique_pids - seen_pids
        extra_v = seen_pids - critique_pids
        if missing_v:
            errors.append(f"Missing verdicts for critiqued pitchIds: {sorted(missing_v)}.")
        if extra_v:
            errors.append(f"Extra verdicts for unknown pitchIds: {sorted(extra_v)}.")

    if must_read_count > max_shortlist:
        errors.append(
            f"Quota exceeded: {must_read_count} must_read papers (limit: <= {max_shortlist})."
        )
    return errors


DECISION_RANK = {"must_read": 3, "recommended": 2, "skim": 1, "skip": 0}


def render_digest(triage_dir: Path) -> str:
    pitches = {p["pitchId"]: p for p in load_json(triage_dir / "01_pitches.json")}
    critiques = {c["pitchId"]: c for c in load_json(triage_dir / "02_critiques.json")}
    rebuttals = {r["pitchId"]: r for r in load_json(triage_dir / "03_rebuttals.json")}
    verdicts = load_json(triage_dir / "04_verdict.json")

    def rubric_total(v: Dict[str, Any]) -> int:
        r = v.get("rubric") or {}
        return sum(int(r.get(k, 0)) for k in RUBRIC_KEYS)

    verdicts_sorted = sorted(
        verdicts,
        key=lambda v: (
            DECISION_RANK.get(v.get("decision", ""), 0),
            int(v.get("finalScore", 0)),
            int(v.get("venueConfidence") or 0),
            rubric_total(v),
        ),
        reverse=True,
    )
    verdicts_sorted = report_order(triage_dir, verdicts_sorted)

    must_reads = sum(1 for v in verdicts_sorted if v.get("decision") == "must_read")
    recommended = sum(1 for v in verdicts_sorted if v.get("decision") == "recommended")

    lines: List[str] = [
        f"# LabWeeklyLiteratureDigest ({triage_dir.resolve().name})",
        "",
        f"> Generated: {dt.datetime.now().strftime('%Y-%m-%d %H:%M')} | Evaluated: {len(verdicts_sorted)} | "
        f"Must Read: {must_reads} | Recommended: {recommended}",
        "",
    ]

    for idx, v in enumerate(verdicts_sorted, start=1):
        pid = v["pitchId"]
        p = pitches.get(pid, {})
        c = critiques.get(pid, {})
        rb = rebuttals.get(pid, {})
        rub = v.get("rubric", {})
        src = p.get("sourceApiRef") or {}
        ref_link = src.get("url") or (f"https://doi.org/{src['doi']}" if src.get("doi") else "N/A")

        prelim = c.get("preliminaryScore")
        final = v.get("finalScore")
        if isinstance(prelim, int) and isinstance(final, int):
            delta = final - prelim
            delta_str = f"{delta:+d}" if delta != 0 else "0"
            ss_score_str = f"`{prelim} -> {final}` ({delta_str})"
        else:
            ss_score_str = f"`{final}/5`"

        dec_label = v["decision"].replace("_", " ").upper()
        lines.append(f"## {idx}. [{dec_label}] {p.get('title', pid)}")
        vconf = v.get("venueConfidence")
        vconf_str = f"`{vconf}/5`" if isinstance(vconf, int) else "`N/A`"
        journal = src.get("journal") or "Unknown Venue"
        cat = (p.get("category") or "N/A").replace("_", " ")
        lines.append(
            f"- **ID**: `{pid}` | **Score**: {ss_score_str} | "
            f"**Venue Confidence**: {vconf_str} (`{journal}`) | "
            f"**Category**: `{cat}` | "
            f"**Rubric**: `{rubric_total(v)}/20` "
            f"(Novelty `{rub.get('novelty')}`, Rigor `{rub.get('rigor')}`, "
            f"Relevance `{rub.get('labRelevance')}`, Actionability `{rub.get('actionability')}`)"
        )
        lines.append(f"- **Link**: {ref_link}")
        if p.get("labRelevance"):
            lines.append(f"- **Why It Matters for Our Lab**: {p.get('labRelevance')}")
        takeaways = p.get("keyTakeaways") or []
        if takeaways:
            lines.append(f"- **Key Takeaways**: {' ; '.join(str(t) for t in takeaways)}")
        lines.append(f"- **Summary**: {p.get('summary', '')}")
        if c.get("questions"):
            q_str = " ; ".join(f"{q['id']}: {q['question']}" for q in c["questions"])
            lines.append(f"- **Critical Questions (Prelim `{prelim}/5`)**: {q_str}")
        if rb.get("answers"):
            a_str = " ; ".join(f"{a['id']}: {a['response']} ({a.get('evidenceUrl', '')})" for a in rb["answers"])
            lines.append(f"- **Evidence Check**: {a_str}")
        lines.append(f"- **Verdict (`{final}/5`)**: {v.get('rationale', '')}")
        lines.append("")

    return "\n".join(lines)


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def render_digest_html(triage_dir: Path) -> str:
    """Deterministically render 01..04 JSON files into a self-contained, interactive HTML weekly report (0 LLM tokens)."""
    pitches = {p["pitchId"]: p for p in load_json(triage_dir / "01_pitches.json")}
    critiques = {c["pitchId"]: c for c in load_json(triage_dir / "02_critiques.json")}
    rebuttals = {r["pitchId"]: r for r in load_json(triage_dir / "03_rebuttals.json")}
    verdicts = load_json(triage_dir / "04_verdict.json")

    def rubric_total(v: Dict[str, Any]) -> int:
        r = v.get("rubric") or {}
        return sum(int(r.get(k, 0)) for k in RUBRIC_KEYS)

    verdicts_sorted = sorted(
        verdicts,
        key=lambda v: (
            DECISION_RANK.get(v.get("decision", ""), 0),
            int(v.get("finalScore", 0)),
            int(v.get("venueConfidence") or 0),
            rubric_total(v),
        ),
        reverse=True,
    )
    verdicts_sorted = report_order(triage_dir, verdicts_sorted)

    counts = {d: 0 for d in ("must_read", "recommended", "skim", "skip")}
    for v in verdicts_sorted:
        d = v.get("decision", "")
        if d in counts:
            counts[d] += 1

    run_label = triage_dir.resolve().name
    gen_time = dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    cards_html: List[str] = []
    for idx, v in enumerate(verdicts_sorted, start=1):
        pid = v["pitchId"]
        dec = v.get("decision", "skim")
        p = pitches.get(pid, {})
        c = critiques.get(pid, {})
        rb = rebuttals.get(pid, {})
        rub = v.get("rubric") or {}
        src = p.get("sourceApiRef") or {}
        ref_link = src.get("url") or (f"https://doi.org/{src['doi']}" if src.get("doi") else "")
        doi_label = src.get("doi") or ref_link or "N/A"

        prelim = c.get("preliminaryScore")
        final = v.get("finalScore")
        if isinstance(prelim, int) and isinstance(final, int):
            delta = final - prelim
            if delta > 0:
                delta_cls, delta_txt = "delta-up", f"+{delta}"
            elif delta < 0:
                delta_cls, delta_txt = "delta-down", f"{delta}"
            else:
                delta_cls, delta_txt = "delta-flat", "0"
            score_html = f'<span class="score-pill">{prelim} &rarr; <strong>{final}</strong> <span class="{delta_cls}">({delta_txt})</span></span>'
        else:
            score_html = f'<span class="score-pill"><strong>{_esc(final)}/5</strong></span>'

        rub_bars = []
        for label, key in (("Novelty", "novelty"), ("Rigor", "rigor"), ("Relevance", "labRelevance"), ("Actionability", "actionability")):
            val = int(rub.get(key, 0))
            pct = max(0, min(100, val * 20))
            rub_bars.append(
                f'<div class="rub-item">'
                f'<div class="rub-head"><span>{label}</span><strong>{val}/5</strong></div>'
                f'<div class="rub-track"><div class="rub-fill" style="width:{pct}%"></div></div>'
                f'</div>'
            )

        takeaways_items = [f'<li>{_esc(t)}</li>' for t in (p.get("keyTakeaways") or [])]
        takeaways_html = f'<ul class="qa-list">{"".join(takeaways_items)}</ul>' if takeaways_items else ""

        q_items = []
        for q in (c.get("questions") or []):
            q_items.append(f'<li><span class="qa-id">{_esc(q.get("id"))}</span> {_esc(q.get("question"))}</li>')
        q_html = f'<ul class="qa-list">{"".join(q_items)}</ul>' if q_items else '<p class="muted">No questions.</p>'

        a_items = []
        for a in (rb.get("answers") or []):
            ev = a.get("evidenceUrl") or ""
            ev_link = f' <a class="ev-link" href="{_esc(ev)}" target="_blank" rel="noopener">Source &nearr;</a>' if ev.startswith("http") else ""
            a_items.append(f'<li><span class="qa-id">{_esc(a.get("id"))}</span> {_esc(a.get("response"))}{ev_link}</li>')
        a_html = f'<ul class="qa-list">{"".join(a_items)}</ul>' if a_items else '<p class="muted">No rebuttal.</p>'

        open_attr = " open" if dec == "must_read" else ""
        vconf = v.get("venueConfidence")
        vconf_cls = f"conf-{vconf}" if isinstance(vconf, int) and 1 <= vconf <= 5 else "conf-3"
        vconf_html = f'<span class="conf-pill {vconf_cls}">Venue <strong>{vconf}/5</strong></span>' if isinstance(vconf, int) else ""

        cat = p.get("category") or ""
        cat_labels = {
            "core_research": ("CORE RESEARCH", "cat-core"),
            "methods_tool": ("METHODS / TOOL", "cat-methods"),
            "concept_advance": ("CONCEPT", "cat-concept"),
            "adjacent_field": ("ADJACENT", "cat-adjacent"),
        }
        if cat in cat_labels:
            clbl, ccls = cat_labels[cat]
            cat_html = f'<span class="cat-pill {ccls}">{clbl}</span>'
        else:
            cat_html = ""

        why_lab = p.get("labRelevance") or ""
        why_lab_html = f'<div class="why-box"><strong>Lab Relevance:</strong> {_esc(why_lab)}</div>' if why_lab else ""
        journal_name = src.get("journal") or ""
        journal_html = f'<span class="journal-chip">{_esc(journal_name)}</span> &middot; ' if journal_name else ""
        doi_html = f'<a class="doi-link" href="{_esc(ref_link)}" target="_blank" rel="noopener">{_esc(doi_label)} &nearr;</a>' if ref_link else f'<span class="doi-link">{_esc(doi_label)}</span>'

        cards_html.append(f"""
        <article class="card dec-{_esc(dec)}" data-decision="{_esc(dec)}">
          <div class="card-top">
            <div class="card-badges">
              <span class="rank">#{idx}</span>
              <span class="badge badge-{_esc(dec)}">{_esc(dec.replace("_", " ").upper())}</span>
              {cat_html}
              <span class="pid-chip">{_esc(pid)}</span>
              {score_html}
              {vconf_html}
              <span class="rub-total">Rubric <strong>{rubric_total(v)}/20</strong></span>
            </div>
            <h2 class="card-title">{_esc(p.get("title", pid))}</h2>
            <div class="card-meta">{journal_html}{doi_html}</div>
          </div>

          <div class="rubric-grid">{"".join(rub_bars)}</div>

          <div class="verdict-box">
            <div class="verdict-label">Editorial Verdict ({_esc(final)}/5)</div>
            <p>{_esc(v.get("rationale", ""))}</p>
          </div>

          <details class="sec-details"{open_attr}>
            <summary>Summary, Lab Relevance &amp; Key Takeaways</summary>
            {why_lab_html}
            <p class="sec-body">{_esc(p.get("summary", ""))}</p>
            {takeaways_html}
          </details>

          <details class="sec-details"{open_attr}>
            <summary>Critical Review (Prelim {_esc(prelim)}/5) &amp; Key Questions</summary>
            <div class="sec-body">{q_html}</div>
          </details>

          <details class="sec-details"{open_attr}>
            <summary>Evidence Check &amp; Rebuttal</summary>
            <div class="sec-body">{a_html}</div>
          </details>
        </article>
        """)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>LabWeeklyLiteratureDigest ({_esc(run_label)})</title>
<style>
  :root {{
    --bg: #f6f8fa; --surface: #ffffff; --border: #e2e8f0; --text: #0f172a; --muted: #64748b;
    --green: #059669; --green-bg: #ecfdf5; --indigo: #4f46e5; --indigo-bg: #eef2ff;
    --amber: #d97706; --amber-bg: #fffbeb; --rose: #e11d48; --rose-bg: #fff1f2;
    --accent: #2563eb;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.55; }}
  .wrap {{ max-width: 980px; margin: 0 auto; padding: 28px 20px 60px; }}
  header {{ background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%); color: #fff; border-radius: 14px; padding: 24px 28px; margin-bottom: 20px; }}
  header h1 {{ margin: 0 0 6px; font-size: 1.45rem; letter-spacing: -0.01em; }}
  .sub {{ color: #cbd5e1; font-size: 0.88rem; margin-bottom: 16px; }}
  .kpi-row {{ display: flex; flex-wrap: wrap; gap: 10px; }}
  .kpi {{ background: rgba(255,255,255,0.1); border: 1px solid rgba(255,255,255,0.14); border-radius: 10px; padding: 8px 14px; font-size: 0.84rem; }}
  .kpi strong {{ font-size: 1.05rem; margin-left: 6px; }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; margin-bottom: 18px; background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; position: sticky; top: 10px; z-index: 10; box-shadow: 0 2px 8px rgba(15,23,42,0.05); }}
  .filters {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .fbtn {{ border: 1px solid var(--border); background: #fff; color: var(--text); padding: 6px 12px; border-radius: 999px; font-size: 0.82rem; font-weight: 600; cursor: pointer; transition: all .15s; }}
  .fbtn:hover {{ background: #f1f5f9; }}
  .fbtn.active {{ background: #0f172a; color: #fff; border-color: #0f172a; }}
  .tools-right {{ display: flex; gap: 8px; align-items: center; flex: 1; justify-content: flex-end; min-width: 220px; }}
  #searchBox {{ border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px; font-size: 0.85rem; width: 220px; max-width: 100%; }}
  .card {{ background: var(--surface); border: 1px solid var(--border); border-left: 4px solid var(--border); border-radius: 12px; padding: 20px 22px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(15,23,42,0.04); }}
  .card.dec-must_read {{ border-left-color: var(--green); }}
  .card.dec-recommended {{ border-left-color: var(--indigo); }}
  .card.dec-skim {{ border-left-color: var(--amber); }}
  .card.dec-skip {{ border-left-color: var(--rose); }}
  .card.hidden {{ display: none; }}
  .card-badges {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 8px; font-size: 0.78rem; }}
  .rank {{ font-weight: 700; color: var(--muted); }}
  .badge {{ padding: 3px 9px; border-radius: 999px; font-weight: 700; letter-spacing: 0.02em; }}
  .badge-must_read {{ background: var(--green-bg); color: var(--green); }}
  .badge-recommended {{ background: var(--indigo-bg); color: var(--indigo); }}
  .badge-skim {{ background: var(--amber-bg); color: var(--amber); }}
  .badge-skip {{ background: var(--rose-bg); color: var(--rose); }}
  .pid-chip {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; background: #f1f5f9; color: #334155; padding: 2px 7px; border-radius: 6px; }}
  .score-pill {{ background: #f8fafc; border: 1px solid var(--border); padding: 2px 9px; border-radius: 999px; }}
  .conf-pill {{ padding: 2px 9px; border-radius: 999px; font-weight: 600; border: 1px solid transparent; }}
  .conf-5 {{ background: #ecfdf5; color: #047857; border-color: #a7f3d0; }}
  .conf-4 {{ background: #eff6ff; color: #1d4ed8; border-color: #bfdbfe; }}
  .conf-3 {{ background: #f1f5f9; color: #334155; border-color: #cbd5e1; }}
  .conf-2 {{ background: #fffbeb; color: #b45309; border-color: #fde68a; }}
  .conf-1 {{ background: #fff1f2; color: #be123c; border-color: #fecdd3; }}
  .journal-chip {{ font-weight: 600; color: #334155; }}
  .cat-pill {{ padding: 2px 8px; border-radius: 6px; font-weight: 700; font-size: 0.72rem; letter-spacing: 0.03em; }}
  .cat-core {{ background: #e0f2fe; color: #0369a1; }}
  .cat-methods {{ background: #f3e8ff; color: #7e22ce; }}
  .cat-concept {{ background: #fef3c7; color: #92400e; }}
  .cat-adjacent {{ background: #f1f5f9; color: #475569; }}
  .why-box {{ background: #eff6ff; border-left: 3px solid #3b82f6; border-radius: 6px; padding: 8px 11px; margin: 6px 0 8px; font-size: 0.86rem; color: #1e3a8a; }}
  .delta-up {{ color: var(--green); font-weight: 700; }}
  .delta-down {{ color: var(--rose); font-weight: 700; }}
  .delta-flat {{ color: var(--muted); }}
  .rub-total {{ color: var(--muted); margin-left: auto; }}
  .card-title {{ margin: 4px 0 6px; font-size: 1.12rem; line-height: 1.35; }}
  .card-meta {{ margin-bottom: 14px; font-size: 0.83rem; }}
  .doi-link, .ev-link {{ color: var(--accent); text-decoration: none; font-weight: 500; }}
  .doi-link:hover, .ev-link:hover {{ text-decoration: underline; }}
  .rubric-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }}
  @media (max-width: 640px) {{ .rubric-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
  .rub-item {{ background: #f8fafc; border: 1px solid var(--border); border-radius: 8px; padding: 7px 10px; }}
  .rub-head {{ display: flex; justify-content: space-between; font-size: 0.76rem; color: var(--muted); margin-bottom: 5px; }}
  .rub-head strong {{ color: var(--text); }}
  .rub-track {{ height: 6px; background: #e2e8f0; border-radius: 999px; overflow: hidden; }}
  .rub-fill {{ height: 100%; background: #3b82f6; border-radius: 999px; }}
  .verdict-box {{ background: #f8fafc; border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; margin-bottom: 12px; }}
  .verdict-label {{ font-size: 0.76rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: #334155; margin-bottom: 4px; }}
  .verdict-box p {{ margin: 0; font-size: 0.92rem; }}
  .sec-details {{ border-top: 1px solid #f1f5f9; padding-top: 8px; margin-top: 8px; }}
  .sec-details summary {{ cursor: pointer; font-weight: 600; font-size: 0.88rem; color: #334155; padding: 4px 0; list-style: none; }}
  .sec-details summary::before {{ content: "▸ "; color: var(--muted); }}
  .sec-details[open] summary::before {{ content: "▾ "; }}
  .sec-body {{ margin: 6px 0 4px; font-size: 0.89rem; color: #334155; }}
  .qa-list {{ margin: 4px 0; padding-left: 18px; }}
  .qa-list li {{ margin-bottom: 6px; }}
  .qa-id {{ display: inline-block; font-family: ui-monospace, Menlo, monospace; font-size: 0.76rem; font-weight: 700; background: #e2e8f0; color: #0f172a; padding: 1px 5px; border-radius: 4px; margin-right: 4px; }}
  .muted {{ color: var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>LabWeeklyLiteratureDigest</h1>
    <div class="sub">Window: <strong>{_esc(run_label)}</strong> &middot; Generated: {_esc(gen_time)}</div>
    <div class="kpi-row">
      <div class="kpi">Evaluated<strong>{len(verdicts_sorted)}</strong></div>
      <div class="kpi">Must Read<strong>{counts["must_read"]}</strong></div>
      <div class="kpi">Recommended<strong>{counts["recommended"]}</strong></div>
      <div class="kpi">Skim<strong>{counts["skim"]}</strong></div>
      <div class="kpi">Skip<strong>{counts["skip"]}</strong></div>
    </div>
  </header>

  <div class="toolbar">
    <div class="filters">
      <button class="fbtn active" data-filter="all">All ({len(verdicts_sorted)})</button>
      <button class="fbtn" data-filter="must_read">Must Read ({counts["must_read"]})</button>
      <button class="fbtn" data-filter="recommended">Recommended ({counts["recommended"]})</button>
      <button class="fbtn" data-filter="skim">Skim ({counts["skim"]})</button>
      <button class="fbtn" data-filter="skip">Skip ({counts["skip"]})</button>
    </div>
    <div class="tools-right">
      <input id="searchBox" type="search" placeholder="Filter by keyword, DOI, journal..." />
      <button class="fbtn" id="toggleAllBtn" type="button">Expand All</button>
    </div>
  </div>

  <main id="cards">
    {"".join(cards_html)}
  </main>
</div>
<script>
  const btns = document.querySelectorAll('.fbtn[data-filter]');
  const cards = document.querySelectorAll('.card');
  const searchBox = document.getElementById('searchBox');
  const toggleBtn = document.getElementById('toggleAllBtn');
  let activeFilter = 'all';
  let allExpanded = false;

  function applyFilters() {{
    const q = searchBox.value.trim().toLowerCase();
    cards.forEach(c => {{
      const matchDec = activeFilter === 'all' || c.dataset.decision === activeFilter;
      const matchText = !q || c.textContent.toLowerCase().includes(q);
      c.classList.toggle('hidden', !(matchDec && matchText));
    }});
  }}
  btns.forEach(b => b.addEventListener('click', () => {{
    btns.forEach(x => x.classList.remove('active'));
    b.classList.add('active');
    activeFilter = b.dataset.filter;
    applyFilters();
  }}));
  searchBox.addEventListener('input', applyFilters);
  toggleBtn.addEventListener('click', () => {{
    allExpanded = !allExpanded;
    document.querySelectorAll('.sec-details').forEach(d => d.open = allExpanded);
    toggleBtn.textContent = allExpanded ? 'Collapse All' : 'Expand All';
  }});
</script>
</body>
</html>
"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Lab Weekly Digest Schema Validator & Report Renderer")
    parser.add_argument("--stage", choices=["pitch", "critique", "rebuttal", "verdict"])
    parser.add_argument("--file", help="Path to JSON file to validate")
    parser.add_argument("--critique-file", help="Optional 02_critiques.json for 1-to-1 rebuttal/verdict check")
    parser.add_argument("--max-must-read", "--max-shortlist", dest="max_must_read", type=int, default=5, help="Max must_read papers per digest (default 5)")
    parser.add_argument("--render-digest", action="store_true", help="Render digest.md and digest.html from 01..04 JSON files")
    parser.add_argument("--triage-dir", help="Directory containing 01_pitches.json..04_verdict.json")
    parser.add_argument("--output", help="Output path for rendered digest.md")
    parser.add_argument("--output-html", help="Optional output path for rendered digest.html (auto-generated beside digest.md if omitted)")
    args = parser.parse_args(argv)

    if args.render_digest:
        if not args.triage_dir:
            print("ERROR: --triage-dir is required with --render-digest", file=sys.stderr)
            return 2
        tdir = Path(args.triage_dir)
        md = render_digest(tdir)
        out_path = Path(args.output) if args.output else (tdir / "digest.md")
        out_path.write_text(md, encoding="utf-8")
        html_str = render_digest_html(tdir)
        html_path = Path(args.output_html) if args.output_html else out_path.with_suffix(".html")
        html_path.write_text(html_str, encoding="utf-8")
        print(f"OK: rendered digest -> {out_path} & {html_path}")
        return 0

    if not args.stage or not args.file:
        parser.error("--stage and --file are required (or use --render-digest --triage-dir DIR)")

    data = load_json(Path(args.file))
    if args.stage == "pitch":
        errors = validate_pitches(data)
    elif args.stage == "critique":
        errors = validate_critiques(data)
    elif args.stage == "rebuttal":
        crit = load_json(Path(args.critique_file)) if args.critique_file else None
        errors = validate_rebuttals(data, critiques=crit)
    else:
        crit = load_json(Path(args.critique_file)) if args.critique_file else None
        errors = validate_verdicts(data, max_shortlist=args.max_must_read, critiques=crit)

    if errors:
        print(f"FAIL ({args.stage}): {len(errors)} error(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(f"PASS ({args.stage}): {len(data)} item(s) validated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
