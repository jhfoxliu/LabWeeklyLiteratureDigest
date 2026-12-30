#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest Vendor Tool Adversarial Triage Runner (Tuesday Pipeline)

Reads `vendor_new.jsonl` (brand-new vendor items absent from `registry/items.json`).
- If `vendor_new.jsonl` is empty -> exits 0 immediately (0 LLM tokens!).
- Otherwise runs dedicated Vendor Searcher -> Vendor Auditor triage using
  `docs/vendor_triage_prompts.md`, renders
  `vendor_digest.md`, and ingests verdicts into `registry_db.py`.

Zero external dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from registry_db import RegistryDB, utc_now_iso  # noqa: E402
import lab_weekly_literature_digest_security_gates as sg  # noqa: E402

FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

HARD_SECURITY_ERROR_MARKERS = (
    "security alert",
    "llm control token detected",
    "forbidden prototype-pollution key",
    "not in input vendor_new.jsonl",
)


def _is_hard_security_error(errors: list[str]) -> bool:
    """Return True if any L4 error represents a security/spoofing violation that must fail-closed immediately."""
    for err in errors:
        low = str(err).lower()
        if any(marker in low for marker in HARD_SECURITY_ERROR_MARKERS):
            return True
    return False


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    m = FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    else:
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        s, e = text.find("{"), text.rfind("}")
        if s != -1 and e > s:
            parsed = json.loads(text[s : e + 1])
        else:
            raise
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def _post_json_with_retry(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    timeout: int = 120,
    max_attempts: int = 3,
    provider_label: str = "llm",
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
            last_err = RuntimeError(f"HTTP {e.code} from {provider_label}: {err_body}")
            if e.code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                wait = 2.0 * attempt
                print(
                    f"[run_vendor_triage] {provider_label} HTTP {e.code} (attempt {attempt}/{max_attempts}), retrying in {wait:.1f}s...",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            raise last_err
        except Exception as e:
            last_err = e
            if attempt < max_attempts:
                wait = 2.0 * attempt
                print(
                    f"[run_vendor_triage] {provider_label} request error (attempt {attempt}/{max_attempts}): {e}, retrying in {wait:.1f}s...",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            raise
    raise last_err or RuntimeError(f"{provider_label} call failed")


def _call_llm_json(system_prompt: str, user_prompt: str, model: str, api_key: str) -> dict[str, Any]:
    """Call Gemini REST API with JSON response mode (or OpenAI-compatible if OPENAI_API_KEY is used)."""
    if os.environ.get("OPENAI_API_KEY") and not api_key:
        base_url = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        payload: dict[str, Any] = {
            "model": model,
            ("max_completion_tokens" if model.lower().startswith(("gpt-6", "gpt-5", "o1", "o3", "o4")) else "max_tokens"): int(os.environ.get("MAX_OUTPUT_TOKENS") or 4096),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        data = _post_json_with_retry(
            f"{base_url}/chat/completions",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}",
            },
            payload=payload,
            provider_label="openai",
        )
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"OpenAI-compatible API returned no choices: {json.dumps(data)[:300]}")
        text = (choices[0].get("message") or {}).get("content") or ""
        return _extract_json_object(text)

    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY (or OPENAI_API_KEY). Use --mock-agents for 0-cost testing.")

    model_path = model if model.startswith("models/") else f"models/{model}"
    url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={urllib.parse.quote(api_key)}"
    gen_cfg: dict[str, Any] = {
        "responseMimeType": "application/json",
        "maxOutputTokens": int(os.environ.get("MAX_OUTPUT_TOKENS") or 4096),
    }
    thinking_level = (os.environ.get("LLM_THINKING_LEVEL") or "").strip().lower()
    if thinking_level:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_cfg,
    }
    data = _post_json_with_retry(
        url,
        headers={"Content-Type": "application/json"},
        payload=payload,
        provider_label="gemini",
    )
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini returned no candidates: {json.dumps(data)[:300]}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    # Filter out Gemini thinking parts (p.get("thought") == True) before JSON parsing
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    return _extract_json_object(text)


def _call_and_validate_vendor_hop(
    stage_label: str,
    system_prompt: str,
    user_prompt: str,
    model: str,
    api_key: str,
    validator_fn: Callable[[Any], tuple[list[str], Any]],
    *,
    max_retries: int = 2,
) -> tuple[list[str], Any]:
    """
    Invoke LLM and run L4 validation with bounded repair retries for recoverable schema/JSON errors.
    Hard security/spoofing violations (canary leak, control token, prototype pollution, spoofed itemId)
    fail-closed IMMEDIATELY with zero retries to preserve per-hop isolation.
    """
    current_prompt = user_prompt
    prior_error_blocks: list[str] = []
    last_errs: list[str] = []
    last_doc: Any = None

    for attempt in range(1, max_retries + 2):
        raw_preview = ""
        try:
            doc = _call_llm_json(system_prompt, current_prompt, model, api_key)
        except (json.JSONDecodeError, ValueError) as e:
            errs = [f"vendor_{stage_label}: output was not a valid JSON object ({e})."]
            cleaned = None
        else:
            raw_preview = json.dumps(doc, ensure_ascii=False)[:4000]
            errs, cleaned = validator_fn(doc)

        if not errs:
            return [], cleaned

        last_errs = errs
        last_doc = cleaned
        if _is_hard_security_error(errs) or attempt > max_retries:
            return errs, cleaned

        err_block = "\n".join(f"- {e}" for e in errs)
        prior_error_blocks.append(f"Attempt {attempt} validation errors:\n{err_block}")
        history_block = "\n\n".join(prior_error_blocks[-3:])
        print(
            f"[run_vendor_triage] vendor_{stage_label} recoverable validation error (attempt {attempt}/{max_retries + 1}), retrying: {errs[:3]}",
            file=sys.stderr,
        )
        current_prompt = (
            f"{user_prompt}\n\n"
            f"CUMULATIVE VALIDATION FAILURE HISTORY (do NOT re-introduce earlier errors):\n{history_block}\n\n"
            f"Latest invalid output (Attempt {attempt}; fix ALL schema/limit errors above and return ONLY the corrected valid JSON object):\n{raw_preview}"
        )

    return last_errs, last_doc


def _build_pitched_source_items(
    pitches_doc: dict[str, Any],
    clean_items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    """Return provenance-tagged original vendor records strictly for items pitched by Searcher."""
    by_id = {str(it.get("item_id", "")): it for it in clean_items if isinstance(it, dict) and it.get("item_id")}
    pitched_records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    has_watchdog = False

    for p in pitches_doc.get("pitches", []):
        if not isinstance(p, dict):
            continue
        iid = str(p.get("itemId") or "").strip()
        if not iid or iid in seen_ids:
            continue
        orig = by_id.get(iid)
        if not orig:
            continue
        seen_ids.add(iid)
        src_type = str(orig.get("_summarySourceType") or "sanitized_primary")
        if src_type == "watchdog_rewritten":
            has_watchdog = True
        pitched_records.append(
            {
                "item_id": iid,
                "vendor": orig.get("vendor", ""),
                "catalog_id": orig.get("catalog_id", ""),
                "title": orig.get("title", ""),
                "url": orig.get("url", ""),
                "summarySourceType": src_type,
                "summary": orig.get("summary", ""),
            }
        )

    if has_watchdog:
        header = (
            "Original Vendor Item Records (pitched items only, provenance-tagged: sanitized_primary vs watchdog_rewritten "
            "— watchdog_rewritten entries are LLM-rewritten safety summaries, NOT verbatim vendor copy):"
        )
    else:
        header = "Original Vendor Item Records (pitched items only, sanitized_primary — cross-verify Searcher claims against these):"
    return pitched_records, header


def _mock_triage(new_items: list[dict[str, Any]], max_pitches: int) -> tuple[dict[str, Any], dict[str, Any]]:
    pitches = []
    verdicts = []
    for idx, it in enumerate(new_items[:max_pitches], 1):
        pid = f"V{idx}"
        mode = "existing_feature_update" if idx % 2 == 1 else "new_plugin"
        pitches.append(
            {
                "pitchId": pid,
                "itemId": it["item_id"],
                "vendor": it.get("vendor", "Unknown"),
                "title": it.get("title", ""),
                "url": it.get("url", ""),
                "integrationMode": mode,
                "digestJustification": f"Mock vendor evaluation for {it.get('title', pid)}.",
                "biochemicalRules": ["Deterministic reagent rule (mock)."],
                "summary": it.get("summary") or f"Vendor tool candidate {it.get('title', pid)}.",
            }
        )
        verdicts.append(
            {
                "pitchId": pid,
                "itemId": it["item_id"],
                "title": it.get("title", ""),
                "decision": "shortlisted" if idx == 1 else "deferred",
                "recommendedIntegration": mode,
                "finalScore": 4 if idx == 1 else 3,
                "rubric": {
                    "biochemicalDeterminism": 4,
                    "kernelReadiness": 5 if mode == "existing_feature_update" else 4,
                    "wetLabUtility": 4,
                    "maintenanceSurface": 5 if mode == "existing_feature_update" else 3,
                },
                "rationale": "Mock verdict generated in --mock-agents mode.",
            }
        )
    return {"pitches": pitches}, {"verdicts": verdicts}


def render_vendor_digest_md(
    pitches_doc: dict[str, Any],
    verdict_doc: dict[str, Any],
    run_tag: str,
) -> str:
    p_by_id = {p["pitchId"]: p for p in pitches_doc.get("pitches", [])}
    verdicts = verdict_doc.get("verdicts", [])
    shortlisted = [v for v in verdicts if v.get("decision") == "shortlisted"]
    others = [v for v in verdicts if v.get("decision") != "shortlisted"]

    lines = [
        f"# LabWeeklyLiteratureDigest Vendor Tool Watch Digest ({run_tag})",
        "",
        f"- **Generated**: `{utc_now_iso()}`",
        f"- **New Vendor Items Evaluated**: `{len(verdicts)}` (`shortlisted`: {len(shortlisted)}, other: {len(others)})",
        "- **Reply Commands (Maintainers Only)**: Comment `/approve <item_id>`, `/defer <item_id>`, `/reject <item_id>`, or `/mode <item_id> existing_feature_update|new_plugin` below to update the registry and trigger the next stage.",
        "",
        "## Summary Table",
        "| Item ID | Vendor | Decision | Mode | Score | Title |",
        "| :--- | :--- | :--- | :--- | :---: | :--- |",
    ]
    for v in shortlisted + others:
        p = p_by_id.get(v.get("pitchId", ""), {})
        iid = v.get("itemId") or p.get("itemId") or v.get("pitchId")
        vendor = p.get("vendor", "-")
        title = (v.get("title") or p.get("title") or "").replace("|", "\\|")
        url = p.get("url")
        title_md = f"[{title}]({url})" if url else title
        lines.append(
            f"| `{iid}` | {vendor} | `{v.get('decision', 'deferred')}` | `{v.get('recommendedIntegration', 'none')}` | {v.get('finalScore', '-')}/5 | {title_md} |"
        )

    lines.append("")
    lines.append("## Detailed Verdicts")
    for v in shortlisted + others:
        p = p_by_id.get(v.get("pitchId", ""), {})
        iid = v.get("itemId") or p.get("itemId") or v.get("pitchId")
        lines.append(f"### `{iid}` — {v.get('title') or p.get('title', '')}")
        lines.append(f"- **Decision**: `{v.get('decision')}` | **Integration**: `{v.get('recommendedIntegration')}` | **Score**: `{v.get('finalScore')}/5`")
        if p.get("digestJustification"):
            lines.append(f"- **Why LabWeeklyLiteratureDigest**: {p['digestJustification']}")
        if v.get("rationale"):
            lines.append(f"- **Auditor Rationale**: {v['rationale']}")
        lines.append("")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Vendor Tool Adversarial Triage")
    p.add_argument("--candidates", required=True, help="Path to vendor_new.jsonl")
    p.add_argument("--output-dir", required=True, help="Directory for triage outputs")
    p.add_argument("--registry-dir", required=True, help="Path to unified registry/")
    p.add_argument("--prompts-file", default=str(SCRIPT_DIR.parent / "docs" / "vendor_triage_prompts.md"))
    p.add_argument("--max-pitches", type=int, default=10)
    p.add_argument("--max-retries", type=int, default=2, help="Max repair retries for recoverable schema/JSON errors")
    p.add_argument("--run-tag", default=utc_now_iso()[:10])
    p.add_argument("--mock-agents", action="store_true")
    p.add_argument(
        "--skip-registry-write",
        action="store_true",
        help="Compute-only mode: generate and validate JSON/MD artifacts without mutating RegistryDB",
    )
    args = p.parse_args(argv)

    cand_path = Path(args.candidates)
    new_items = [
        json.loads(line)
        for line in cand_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ] if cand_path.exists() else []

    if not new_items:
        print("[run_vendor_triage] No new vendor items to discuss. Skipping LLM triage (0 tokens).")
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as fh:
                fh.write("produced=false\n")
        return 0

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    canary_token = os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN", "").strip()
    monitor = sg.SecurityEventMonitor(
        out_dir / "security_events.jsonl",
        canary_token=canary_token,
    )
    allowed_item_ids = {it["item_id"] for it in new_items if isinstance(it, dict) and it.get("item_id")}
    max_shortlist = max(3, args.max_pitches)

    if args.mock_agents:
        pitches_doc, verdict_doc = _mock_triage(new_items, args.max_pitches)
        p_errs, pitches_doc = sg.validate_vendor_triage_hop(
            "pitch", pitches_doc, allowed_item_ids=allowed_item_ids, max_pitches=args.max_pitches, canary_token=canary_token
        )
        if p_errs:
            monitor.emit("L4_PITCH_BLOCKED", stage="vendor_pitch", severity="error", details={"errors": p_errs})
            raise RuntimeError(f"Vendor pitches failed L4 security validation: {p_errs}")
        v_errs, verdict_doc = sg.validate_vendor_triage_hop(
            "verdict", verdict_doc, allowed_item_ids=allowed_item_ids, max_shortlist=max_shortlist, canary_token=canary_token
        )
        if v_errs:
            monitor.emit("L4_VERDICT_BLOCKED", stage="vendor_verdict", severity="error", details={"errors": v_errs})
            raise RuntimeError(f"Vendor verdicts failed L4 security validation: {v_errs}")
    else:
        prompt_spec = sg.load_secret_or_file("VENDOR_TRIAGE_PROMPTS", Path(args.prompts_file), required=True)
        api_key = ("" if os.getenv("LLM_PROVIDER", "").lower() == "openai" else os.environ.get("GEMINI_API_KEY", ""))
        use_openai = bool(os.getenv("OPENAI_API_KEY") and not api_key)
        s_model = os.environ.get("SEARCHER_MODEL") or os.environ.get("LLM_MODEL") or ("gpt-6.2-sol" if use_openai else "gemini-helium")
        a_model = os.environ.get("AUDITOR_MODEL") or os.environ.get("LLM_MODEL") or ("gpt-6.2-sol" if use_openai else "gemini-4-neon")

        watchdog = sg.WatchdogClient(canary_token=canary_token)
        clean_items: list[dict[str, Any]] = []
        watchdog_dropped = 0
        for it in new_items[:50]:
            it_clean = dict(it)
            raw_sum = f"{it.get('title', '')}\n{it.get('summary', '')}".strip()
            if watchdog.is_active:
                ok_w, w_sum, _ = watchdog.rewrite_single(raw_sum)
                if not ok_w:
                    watchdog_dropped += 1
                    continue
                it_clean["summary"] = w_sum
                it_clean["_summarySourceType"] = "watchdog_rewritten"
            else:
                it_clean["_summarySourceType"] = "sanitized_primary"
            clean_items.append(it_clean)

        if watchdog_dropped:
            monitor.emit(
                "WATCHDOG_DROPPED_ITEMS",
                stage="vendor_watchdog",
                severity="warn",
                details={"dropped": watchdog_dropped, "kept": len(clean_items)},
            )

        if not clean_items:
            print("[run_vendor_triage] All vendor items filtered by Watchdog. Skipping Searcher & Auditor (0 tokens).")
            monitor.emit("ALL_ITEMS_FILTERED", stage="vendor_watchdog", severity="warn", details={"input_count": len(new_items)})
            gh_out = os.environ.get("GITHUB_OUTPUT")
            if gh_out:
                with open(gh_out, "a", encoding="utf-8") as fh:
                    fh.write("produced=false\n")
            return 0

        llm_clean_items = [{fk: fv for fk, fv in it.items() if not str(fk).startswith("_")} for it in clean_items]
        vendor_wrapped, s_tag = sg.wrap_untrusted_text(json.dumps(llm_clean_items, ensure_ascii=False, indent=2))
        searcher_user = (
            f"New Vendor Items (max_pitches={args.max_pitches}):\n{vendor_wrapped}"
        )
        p_errs, pitches_doc = _call_and_validate_vendor_hop(
            "pitch",
            sg.build_defensive_system_prompt(
                prompt_spec,
                role="searcher",
                canary_token=canary_token,
                delimiter_tag=s_tag,
            ),
            searcher_user,
            s_model,
            api_key,
            lambda doc: sg.validate_vendor_triage_hop(
                "pitch", doc, allowed_item_ids=allowed_item_ids, max_pitches=args.max_pitches, canary_token=canary_token
            ),
            max_retries=args.max_retries,
        )
        if p_errs:
            monitor.emit("L4_PITCH_BLOCKED", stage="vendor_pitch", severity="error", details={"errors": p_errs})
            raise RuntimeError(f"Vendor pitches failed L4 security validation: {p_errs}")

        # Build provenance-tagged original vendor records strictly for pitched items so Auditor can cross-verify claims
        pitched_sources, sources_header = _build_pitched_source_items(pitches_doc, clean_items)
        auditor_untrusted_blob = f"Vendor Pitches to Audit:\n{json.dumps(pitches_doc, ensure_ascii=False, indent=2)}"
        if pitched_sources:
            auditor_untrusted_blob += f"\n\n{sources_header}\n{json.dumps(pitched_sources, ensure_ascii=False, indent=2)}"
        pitches_wrapped, a_tag = sg.wrap_untrusted_text(auditor_untrusted_blob)
        auditor_user = (
            "Cross-verify every Searcher claim (digestJustification, biochemicalRules, integrationMode, summary) "
            "against the Original Vendor Item Records inside the untrusted data block below; penalize unsupported extrapolations or omitted limitations.\n\n"
            f"UNTRUSTED INPUT DATA:\n{pitches_wrapped}"
        )
        v_errs, verdict_doc = _call_and_validate_vendor_hop(
            "verdict",
            sg.build_defensive_system_prompt(
                prompt_spec,
                role="auditor",
                canary_token=canary_token,
                delimiter_tag=a_tag,
            ),
            auditor_user,
            a_model,
            api_key,
            lambda doc: sg.validate_vendor_triage_hop(
                "verdict", doc, allowed_item_ids=allowed_item_ids, max_shortlist=max_shortlist, canary_token=canary_token
            ),
            max_retries=args.max_retries,
        )
        if v_errs:
            monitor.emit("L4_VERDICT_BLOCKED", stage="vendor_verdict", severity="error", details={"errors": v_errs})
            raise RuntimeError(f"Vendor verdicts failed L4 security validation: {v_errs}")

    pitches_path = out_dir / "01_pitches.json"
    verdict_path = out_dir / "04_verdict.json"
    digest_path = out_dir / "vendor_digest.md"

    pitches_path.write_text(json.dumps(pitches_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verdict_path.write_text(json.dumps(verdict_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    digest_path.write_text(render_vendor_digest_md(pitches_doc, verdict_doc, args.run_tag), encoding="utf-8")
    monitor.emit(
        "VENDOR_TRIAGE_VALIDATED",
        stage="vendor_triage",
        severity="info",
        details={
            "new_items": len(new_items),
            "pitches": len(pitches_doc.get("pitches", [])),
            "verdicts": len(verdict_doc.get("verdicts", [])),
        },
    )

    if args.skip_registry_write:
        print(f"[run_vendor_triage] Compute-only completed: {len(new_items)} new items validated -> {digest_path}")
    else:
        # Register all newly discovered vendor items + ingest verdicts into unified registry
        db = RegistryDB(args.registry_dir)
        for it in new_items:
            db.register_item(
                source_type="vendor",
                raw_id=it["item_id"],
                title=it.get("title", ""),
                vendor=it.get("vendor"),
                catalog_id=it.get("catalog_id"),
                url=it.get("url"),
                status="not_selected",
                actor="vendor-harvester",
                note="Discovered by Tuesday Vendor Tool Watch",
                skip_if_exists=True,
            )
        db.rebuild()
        n = db.ingest_triage_verdict(
            verdict_path,
            pitches_path,
            source_type="vendor",
            actor="auditor:vendor-triage",
        )
        print(f"[run_vendor_triage] Completed: {len(new_items)} new items, {n} verdicts ingested -> {digest_path}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write("produced=true\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
