#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest Vendor Tool Adversarial Triage Runner (Tuesday Pipeline)

Reads `vendor_new.jsonl` (brand-new vendor items absent from `registry/items.json`).
- If `vendor_new.jsonl` is empty -> exits 0 immediately (0 LLM tokens!).
- Otherwise runs dedicated Vendor Searcher -> Vendor Auditor triage using
  `docs/vendor_triage_prompts.md` + `docs/lab_weekly_literature_digest_capabilities.md`, renders
  `vendor_digest.md`, and ingests verdicts into `registry_db.py`.

Zero external dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from registry_db import RegistryDB, utc_now_iso  # noqa: E402
import lab_weekly_literature_digest_security_gates as sg  # noqa: E402


def _call_llm_json(system_prompt: str, user_prompt: str, model: str, api_key: str) -> dict[str, Any]:
    """Call Gemini REST API with JSON response mode (or OpenAI-compatible if OPENAI_API_KEY is used)."""
    if os.environ.get("OPENAI_API_KEY") and not api_key:
        base_url = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        payload = {
            "model": model,
            ("max_completion_tokens" if model.startswith("gpt-6.2-sol") else "max_tokens"): int(os.environ.get("MAX_OUTPUT_TOKENS") or 4096),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}",
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
        return json.loads(text)

    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY (or OPENAI_API_KEY). Use --mock-agents for 0-cost testing.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": int(os.environ.get("MAX_OUTPUT_TOKENS") or 4096)},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    return json.loads(text)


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
                "oglJustification": f"Mock vendor evaluation for {it.get('title', pid)}.",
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
        if p.get("oglJustification"):
            lines.append(f"- **Why LabWeeklyLiteratureDigest**: {p['oglJustification']}")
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
    p.add_argument("--capabilities-file", default=str(SCRIPT_DIR.parent / "docs" / "lab_weekly_literature_digest_capabilities.md"))
    p.add_argument("--max-pitches", type=int, default=10)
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

    canary_token = (os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN") or os.environ.get("OGL_CANARY_TOKEN", "")).strip()
    monitor = sg.SecurityEventMonitor(
        out_dir / "security_events.jsonl",
        canary_token=canary_token,
    )
    allowed_item_ids = {it["item_id"] for it in new_items if isinstance(it, dict) and it.get("item_id")}

    if args.mock_agents:
        pitches_doc, verdict_doc = _mock_triage(new_items, args.max_pitches)
        p_errs, pitches_doc = sg.validate_vendor_triage_hop(
            "pitch", pitches_doc, allowed_item_ids=allowed_item_ids, max_pitches=args.max_pitches, canary_token=canary_token
        )
        if p_errs:
            monitor.emit("L4_PITCH_BLOCKED", stage="vendor_pitch", severity="error", details={"errors": p_errs})
            raise RuntimeError(f"Vendor pitches failed L4 security validation: {p_errs}")
    else:
        prompt_spec = sg.load_secret_or_file("VENDOR_TRIAGE_PROMPTS", Path(args.prompts_file), required=True)
        caps_text = Path(args.capabilities_file).read_text(encoding="utf-8") if Path(args.capabilities_file).exists() else ""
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

        vendor_wrapped, s_tag = sg.wrap_untrusted_text(json.dumps(clean_items, ensure_ascii=False, indent=2))
        searcher_user = (
            f"OGV Current Capabilities:\n{caps_text[:12000]}\n\n"
            f"New Vendor Items (max_pitches={args.max_pitches}):\n{vendor_wrapped}"
        )
        pitches_doc = _call_llm_json(
            sg.build_defensive_system_prompt(
                prompt_spec,
                role="searcher",
                canary_token=canary_token,
                delimiter_tag=s_tag,
            ),
            searcher_user,
            s_model,
            api_key,
        )

        # L4 Per-Hop Isolation: validate & sanitize Searcher output BEFORE invoking Auditor LLM
        p_errs, pitches_doc = sg.validate_vendor_triage_hop(
            "pitch", pitches_doc, allowed_item_ids=allowed_item_ids, max_pitches=args.max_pitches, canary_token=canary_token
        )
        if p_errs:
            monitor.emit("L4_PITCH_BLOCKED", stage="vendor_pitch", severity="error", details={"errors": p_errs})
            raise RuntimeError(f"Vendor pitches failed L4 security validation: {p_errs}")

        pitches_wrapped, a_tag = sg.wrap_untrusted_text(json.dumps(pitches_doc, ensure_ascii=False, indent=2))
        auditor_user = (
            f"OGV Current Capabilities:\n{caps_text[:12000]}\n\n"
            f"Vendor Pitches to Audit:\n{pitches_wrapped}"
        )
        verdict_doc = _call_llm_json(
            sg.build_defensive_system_prompt(
                prompt_spec,
                role="auditor",
                canary_token=canary_token,
                delimiter_tag=a_tag,
            ),
            auditor_user,
            a_model,
            api_key,
        )

    v_errs, verdict_doc = sg.validate_vendor_triage_hop(
        "verdict", verdict_doc, allowed_item_ids=allowed_item_ids, max_shortlist=max(3, args.max_pitches), canary_token=canary_token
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
