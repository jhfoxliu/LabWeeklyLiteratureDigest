#!/usr/bin/env python3
"""
LabWeeklyLiteratureDigest Event-Driven GitHub Issue Responder

Reacts to maintainer comments (`OWNER`, `MEMBER`, `COLLABORATOR`) on tracked
LabWeeklyLiteratureDigest digest Issues (`triage-digest`, `vendor-digest`, `ogl:candidate`).

Two execution paths:
  1. Slash commands (`/approve`, `/spec`, `/approve-and-spec`, `/defer`, `/reject`,
     `/wontdo`, `/indev`, `/done`, `/mode`, `/status`, `/help`):
     - Parsed deterministically at 0 LLM tokens (only `/spec` and `/approve-and-spec`
       invoke the spec generator LLM unless `--mock-agents` is set).
  2. Natural-language maintainer comments:
     - Parsed via a lightweight LLM intent classifier (`RESPONDER_MODEL`).
     - Conservative `noop` fallback prevents spamming the Issue on casual discussion.

All state transitions are appended to `registry/events.jsonl` via `RegistryDB`
and materialized into `items.json`, `ogl_registry.sqlite`, and `STATUS.md`.
Generated TechSpecBrief / KernelRFC drafts are archived under `specs/`.

Zero external dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from registry_db import INTEGRATION_MODES, RegistryDB, utc_now_iso  # noqa: E402
import lab_weekly_literature_digest_security_gates as sg  # noqa: E402

STATUS_LABELS: dict[str, str] = {
    "approved_for_dev": "approved-for-build",
    "spec_ready": "spec-ready",
    "in_dev": "in-dev",
    "implemented": "implemented",
    "needs_kernel_rfc": "needs-kernel-rfc",
    "deferred": "deferred",
    "rejected": "rejected",
    "wont_do": "wont-do",
}

ALL_MANAGED_LABELS = sorted(set(STATUS_LABELS.values()))

SLASH_ACTION_MAP: dict[str, str] = {
    "/approve": "approve",
    "/spec": "spec",
    "/approve-and-spec": "approve_and_spec",
    "/approve+spec": "approve_and_spec",
    "/defer": "defer",
    "/reject": "reject",
    "/wontdo": "wont_do",
    "/wont-do": "wont_do",
    "/indev": "in_dev",
    "/in-dev": "in_dev",
    "/done": "implemented",
    "/implemented": "implemented",
    "/mode": "set_mode",
    "/status": "status",
    "/help": "help",
}

ACTION_TO_STATUS: dict[str, str] = {
    "approve": "approved_for_dev",
    "spec": "spec_ready",
    "approve_and_spec": "spec_ready",
    "defer": "deferred",
    "reject": "rejected",
    "wont_do": "wont_do",
    "in_dev": "in_dev",
    "implemented": "implemented",
}


def _extract_prompt_section(doc_text: str, heading_prefix: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(heading_prefix)}.*?\n(.*?)(?=^##\s+|\Z)",
        re.M | re.S,
    )
    m = pattern.search(doc_text)
    return m.group(1).strip() if m else doc_text.strip()


def _call_llm(
    system_prompt: str,
    user_prompt: str,
    model: str,
    *,
    json_mode: bool = False,
) -> str:
    """Call Gemini REST API (or OpenAI-compatible API when OPENAI_API_KEY is set without GEMINI_API_KEY)."""
    gemini_key = ("" if os.getenv("LLM_PROVIDER", "").lower() == "openai" else os.environ.get("GEMINI_API_KEY", "")).strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    canary_token = (os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN") or os.environ.get("OGL_CANARY_TOKEN", "")).strip()
    max_out = int(os.environ.get("MAX_OUTPUT_TOKENS") or 2048)
    wrapped_user, u_tag = sg.wrap_untrusted_text(sg.sanitize_issue_comment(user_prompt, max_chars=12000)[0])
    hardened_system = sg.build_defensive_system_prompt(system_prompt, role="responder", canary_token=canary_token, delimiter_tag=u_tag)

    if openai_key and not gemini_key:
        base_url = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        payload: dict[str, Any] = {
            "model": model,
            ("max_completion_tokens" if model.startswith("gpt-6.2-sol") else "max_tokens"): max_out,
            "messages": [
                {"role": "system", "content": hardened_system},
                {"role": "user", "content": wrapped_user},
            ],
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {openai_key}",
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        out_text = data["choices"][0]["message"]["content"].strip()
        ok_c, leak = sg.check_canary_and_prompt_leak(out_text, canary_token)
        if not ok_c:
            raise RuntimeError(f"Blocked LLM response ({leak})")
        return out_text

    if not gemini_key:
        raise RuntimeError("Missing GEMINI_API_KEY (or OPENAI_API_KEY). Use --mock-agents for 0-cost testing.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
    gen_cfg: dict[str, Any] = {"maxOutputTokens": max_out}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    payload = {
        "systemInstruction": {"parts": [{"text": hardened_system}]},
        "contents": [{"role": "user", "parts": [{"text": wrapped_user}]}],
    }
    if gen_cfg:
        payload["generationConfig"] = gen_cfg
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    if json_mode:
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    ok_c, leak = sg.check_canary_and_prompt_leak(text, canary_token)
    if not ok_c:
        raise RuntimeError(f'Blocked LLM response ({leak})')
    return text


def _linked_items_for_issue(items: dict[str, dict[str, Any]], issue_number: int) -> list[dict[str, Any]]:
    linked = [rec for rec in items.values() if rec.get("issue_number") == issue_number]
    linked.sort(key=lambda r: (-(r.get("final_score") or 0), r["item_id"]))
    return linked


def _parse_slash_command(comment_body: str) -> dict[str, Any] | None:
    """Parse the first non-empty line if it starts with a known slash command."""
    first_line = ""
    extra_lines: list[str] = []
    for raw in comment_body.splitlines():
        s = raw.strip()
        if not first_line:
            if s:
                first_line = s
        else:
            extra_lines.append(raw)

    if not first_line.startswith("/"):
        return None

    try:
        tokens = shlex.split(first_line)
    except ValueError:
        tokens = first_line.split()

    if not tokens:
        return None
    cmd = tokens[0].lower()
    action = SLASH_ACTION_MAP.get(cmd)
    if not action:
        return None

    rest = tokens[1:]
    integration_mode: str | None = None
    want_spec = action in ("spec", "approve_and_spec")

    # Extract optional flags (--mode <m>, --spec)
    cleaned: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--mode" and i + 1 < len(rest):
            integration_mode = rest[i + 1].strip().lower()
            i += 2
            continue
        if tok == "--spec":
            want_spec = True
            i += 1
            continue
        cleaned.append(tok)
        i += 1

    if action == "approve" and want_spec:
        action = "approve_and_spec"

    target: str | None = None
    note_tokens: list[str] = []

    if action == "set_mode":
        # Support both `/mode new_plugin [note]` (auto-target) and `/mode <target> new_plugin [note]`
        if cleaned and cleaned[0].lower() in INTEGRATION_MODES:
            integration_mode = cleaned[0].lower()
            note_tokens = cleaned[1:]
        elif len(cleaned) >= 2 and cleaned[1].lower() in INTEGRATION_MODES:
            target = cleaned[0]
            integration_mode = cleaned[1].lower()
            note_tokens = cleaned[2:]
        elif cleaned:
            target = cleaned[0]
            note_tokens = cleaned[1:]
    elif action in ("status", "help"):
        pass
    else:
        if cleaned:
            # Treat first token as target if it looks like #N, N, item_id, or contains ':' / '-'
            first_arg = cleaned[0]
            if re.match(r"^#?\d+$", first_arg) or ":" in first_arg or (len(first_arg) >= 4 and "-" in first_arg):
                target = first_arg
                note_tokens = cleaned[1:]
            else:
                # Could be a short keyword target or a note — pass as target_hint so resolver checks cleanly
                target = first_arg
                note_tokens = cleaned[1:]

    note = " ".join(note_tokens).strip()
    if extra_lines:
        tail = "\n".join(extra_lines).strip()
        note = f"{note}\n{tail}".strip() if note else tail

    return {
        "source": "slash",
        "action": action,
        "target": target,
        "integration_mode": integration_mode,
        "note": note,
    }


def _resolve_target(
    target_hint: str | None,
    linked: list[dict[str, Any]],
    all_items: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Resolve target item.
    Returns (matched_record, error_message).
    """
    if not target_hint:
        if len(linked) == 1:
            return linked[0], None
        if len(linked) == 0:
            return None, "No registry items are linked to this Issue yet. Please specify an explicit `item_id`."
        return None, "Multiple items are linked to this Issue. Please specify `#1`, `#2`, or the `item_id`."

    hint = target_hint.strip()

    # 1. Index lookup (#1 or 1) against linked items
    m = re.match(r"^#?(\d+)$", hint)
    if m and linked:
        idx = int(m.group(1))
        if 1 <= idx <= len(linked):
            return linked[idx - 1], None
        return None, f"Index `#{idx}` is out of range (this Issue has {len(linked)} linked item(s))."

    # 2. Exact match in all_items
    if hint in all_items:
        return all_items[hint], None
    low = hint.lower()
    if low in all_items:
        return all_items[low], None

    # 3. Substring / prefix match in linked items first
    linked_matches = [
        r for r in linked
        if low in r["item_id"].lower() or low in (r.get("title") or "").lower()
    ]
    if len(linked_matches) == 1:
        return linked_matches[0], None
    if len(linked_matches) > 1:
        return None, f"Target `{hint}` matched multiple linked items. Please specify `#1`, `#2`, or the full `item_id`."

    # 4. If only 1 item is linked to this Issue and target_hint wasn't an ID at all,
    #    treat target_hint as part of the note and auto-select the sole linked item.
    if len(linked) == 1 and ":" not in hint:
        return linked[0], "__HINT_IS_NOTE__"

    # 5. Substring match across entire registry
    global_matches = [
        r for r in all_items.values()
        if low in r["item_id"].lower()
    ]
    if len(global_matches) == 1:
        return global_matches[0], None

    return None, f"Could not resolve target `{hint}` in the LabWeeklyLiteratureDigest registry."


def _format_linked_table(linked: list[dict[str, Any]]) -> str:
    if not linked:
        return "_No registry items are currently linked to this Issue._"
    lines = [
        "| # | Item ID | Status | Mode | Score | Title |",
        "| :-: | :--- | :--- | :--- | :-: | :--- |",
    ]
    for i, r in enumerate(linked, 1):
        title = (r.get("title") or "").replace("|", "\\|")
        if len(title) > 64:
            title = title[:61] + "..."
        score = f"{r['final_score']}/5" if r.get("final_score") is not None else "-"
        lines.append(
            f"| `#{i}` | `{r['item_id']}` | `{r['status']}` | `{r.get('integration_mode', 'none')}` | {score} | {title} |"
        )
    return "\n".join(lines)


def _help_markdown(linked: list[dict[str, Any]]) -> str:
    return "\n".join(
        [
            "### LabWeeklyLiteratureDigest Issue Responder — Maintainer Commands",
            "",
            "Fast 0-token slash commands (target can be omitted when only 1 item is linked to this Issue):",
            "- `/approve [target] [--mode existing_feature_update|new_plugin|kernel_rfc] [note]` — Mark as `approved_for_dev`",
            "- `/spec [target] [note]` — Draft a `TechSpecBrief` (or `KernelRFC`) and mark as `spec_ready`",
            "- `/approve-and-spec [target] [note]` — Approve and immediately generate the spec draft",
            "- `/mode [target] <existing_feature_update|new_plugin|kernel_rfc|none>` — Update integration mode",
            "- `/defer [target] [note]` — Keep on watchlist (`deferred`)",
            "- `/reject [target] [note]` — Reject (`rejected`)",
            "- `/wontdo [target] [note]` — Close as out of scope (`wont_do`)",
            "- `/indev [target] [note]` / `/done [target] [note]` — Mark `in_dev` or `implemented`",
            "- `/status` — Show current registry state for items on this Issue",
            "",
            "You can also write a normal natural-language instruction (e.g. *\"Approve MB-CasFire as a new plugin and draft a spec\"*).",
            "",
            "#### Linked Registry Items",
            _format_linked_table(linked),
        ]
    )


def _parse_natural_language(
    comment_body: str,
    issue_title: str,
    linked: list[dict[str, Any]],
    prompts_doc: str,
    model: str,
    *,
    mock_agents: bool = False,
) -> dict[str, Any]:
    if mock_agents:
        low = comment_body.lower()
        if "spec" in low and ("approve" in low or "批准" in low or "立项" in low):
            action = "approve_and_spec"
        elif "spec" in low or "方案" in low or "设计" in low:
            action = "spec"
        elif "approve" in low or "批准" in low or "立项" in low:
            action = "approve"
        elif "defer" in low or "延后" in low or "暂缓" in low:
            action = "defer"
        elif "reject" in low or "拒绝" in low:
            action = "reject"
        elif "status" in low or "状态" in low:
            action = "status"
        else:
            action = "noop"
        return {
            "source": "llm_mock",
            "action": action,
            "target": linked[0]["item_id"] if len(linked) == 1 else None,
            "integration_mode": None,
            "note": comment_body.strip()[:200],
        }

    sys_prompt = _extract_prompt_section(prompts_doc, "1.")
    user_payload = {
        "issue_title": issue_title,
        "maintainer_comment": comment_body,
        "linked_items": [
            {
                "index": i,
                "item_id": r["item_id"],
                "title": r.get("title", ""),
                "status": r.get("status", ""),
                "integration_mode": r.get("integration_mode", "none"),
                "vendor": r.get("vendor"),
            }
            for i, r in enumerate(linked, 1)
        ],
    }
    raw = _call_llm(sys_prompt, json.dumps(user_payload, ensure_ascii=False, indent=2), model, json_mode=True)
    parsed = json.loads(raw)
    parsed["source"] = "llm"
    return parsed


def _generate_spec_draft(
    item: dict[str, Any],
    issue_body: str,
    maintainer_note: str,
    capabilities_doc: str,
    prompts_doc: str,
    model: str,
    *,
    mock_agents: bool = False,
) -> tuple[str, str]:
    """Generate a TechSpecBrief or KernelRFC markdown draft. Returns (kind, markdown_text)."""
    is_rfc = item.get("integration_mode") == "kernel_rfc"
    kind = "KernelRFC" if is_rfc else "TechSpecBrief"

    if mock_agents:
        md = "\n".join(
            [
                f"## {kind} Draft (Mock): `{item['item_id']}`",
                "",
                f"- **Title**: {item.get('title', '')}",
                f"- **Integration Mode**: `{item.get('integration_mode', 'new_plugin')}`",
                f"- **Maintainer Note**: {maintainer_note or 'None'}",
                "",
                "### Target Integration",
                f"- Proposed mode: `{item.get('integration_mode', 'new_plugin')}` (mock spec generated with `--mock-agents`).",
                "",
                "### Biochemical & Deterministic Scope",
                "- Core reaction rules: `TBD (verify against vendor datasheet)`.",
                "",
                "### Verification Checklist",
                "1. Deterministic sequence output check in headless kernel.",
                "2. Modal layout overflow check (`auditActiveModalOverflow(1)`).",
            ]
        )
        return kind, md

    section = "3." if is_rfc else "2."
    sys_prompt = _extract_prompt_section(prompts_doc, section)
    user_prompt = (
        f"## Item Metadata\n```json\n{json.dumps(item, ensure_ascii=False, indent=2)}\n```\n\n"
        f"## Maintainer Note\n{maintainer_note or '(none)'}\n\n"
        f"## Issue Context (Excerpt)\n{(issue_body or '')[:3000]}\n\n"
        f"## Current LabWeeklyLiteratureDigest Capabilities (`docs/lab_weekly_literature_digest_capabilities.md`)\n{capabilities_doc[:6000]}\n"
    )
    md = _call_llm(sys_prompt, user_prompt, model, json_mode=False)
    return kind, md


def _safe_spec_filename(item_id: str, kind: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", item_id.lower()).strip("_")[:64]
    prefix = "rfc" if kind == "KernelRFC" else "spec"
    return f"{prefix}_{slug}.md"



def _format_suggested_slash_command(
    action: str,
    item_id: str,
    *,
    req_mode: str | None = None,
    note: str = "",
) -> str:
    cmd_map = {
        "approve": "/approve",
        "approve_and_spec": "/approve-and-spec",
        "spec": "/spec",
        "reject": "/reject",
        "wont_do": "/wontdo",
        "defer": "/defer",
        "set_mode": "/mode",
        "in_dev": "/in-dev",
        "implemented": "/implemented",
    }
    slash = cmd_map.get(action, f"/{action}")
    parts = [slash, item_id]
    if action == "set_mode" and req_mode:
        parts.append(req_mode)
    elif req_mode:
        parts.append(f"mode={req_mode}")
    if note:
        parts.append(note[:120])
    return " ".join(parts)


def apply_verified_plan(
    *,
    plan: dict[str, Any],
    registry_dir: Path,
    actor_permission: str,
) -> dict[str, Any]:
    """Deterministically apply a validated response_plan.json in the privileged publish job (0 LLM calls)."""
    if not plan.get("registry_changed"):
        return {"applied": False, "reason": "plan does not request registry mutation"}

    db = RegistryDB(registry_dir)
    processed_urls = {ev.get("ref_url") for ev in db.read_events() if ev.get("ref_url")}
    decision = sg.PolicyEngine.evaluate_issue_action(
        plan.get("action", "noop"),
        actor=plan.get("actor", "unknown"),
        actor_permission=actor_permission,
        source_kind=plan.get("source_kind", "natural_language"),
        comment_url=plan.get("comment_url", ""),
        processed_comment_urls=processed_urls,
    )
    if not decision.allowed:
        raise RuntimeError(f"Publish-job policy re-validation failed [{decision.code}]: {decision.reason}")

    item_id = plan.get("item_id")
    if not item_id:
        raise RuntimeError("Publish-job plan missing item_id")

    action = plan["action"]
    actor = plan.get("actor", "unknown")
    issue_number = int(plan.get("issue_number", 0))
    comment_url = plan.get("comment_url") or None
    req_mode = plan.get("integration_mode")
    note = plan.get("note") or ""
    target_status = plan.get("target_status")

    if action == "approve_and_spec" and plan.get("prev_status") != "approved_for_dev":
        db.transition(
            item_id=item_id,
            to_status="approved_for_dev",
            actor=actor,
            action="issue_approve",
            integration_mode=req_mode,
            issue_number=issue_number,
            ref_url=comment_url,
            note=note or f"Approved via Issue #{issue_number}",
            force=True,
        )

    db.transition(
        item_id=item_id,
        to_status=target_status,
        actor=actor,
        action="issue_set_mode" if action == "set_mode" else f"issue_{action}",
        integration_mode=req_mode,
        issue_number=issue_number,
        ref_url=comment_url,
        note=note or f"Transitioned to {target_status} via Issue #{issue_number}",
        force=True,
    )
    return {"applied": True, "item_id": item_id, "to_status": target_status}

def process_comment(
    *,
    registry_dir: Path,
    specs_dir: Path,
    prompts_path: Path,
    capabilities_path: Path,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    comment_body: str,
    comment_url: str,
    actor: str,
    responder_model: str,
    spec_model: str,
    actor_permission: str = "",
    mock_agents: bool = False,
    skip_registry_write: bool = False,
    events_out: Path | None = None,
) -> dict[str, Any]:
    canary_token = (os.getenv("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN") or os.environ.get("OGL_CANARY_TOKEN", "")).strip()
    monitor = sg.SecurityEventMonitor(events_out, canary_token=canary_token)

    db = RegistryDB(registry_dir)
    all_items = db.load_items()
    linked = _linked_items_for_issue(all_items, issue_number)
    processed_urls = {ev.get("ref_url") for ev in db.read_events() if ev.get("ref_url")}

    prompts_doc = sg.load_secret_or_file("ISSUE_RESPONDER_PROMPTS", prompts_path, required=False)
    capabilities_doc = capabilities_path.read_text(encoding="utf-8") if capabilities_path.exists() else ""

    cmd = _parse_slash_command(comment_body)
    source_kind = "slash" if cmd is not None else "natural_language"
    if cmd is None:
        nl_comment = comment_body
        if not mock_agents:
            watchdog = sg.WatchdogClient(canary_token=canary_token)
            if watchdog.is_active:
                ok_w, w_text, w_reason = watchdog.rewrite_single(comment_body)
                if not ok_w:
                    monitor.emit(
                        "WATCHDOG_DROPPED_COMMENT",
                        stage="issue_responder",
                        severity="warn",
                        actor=actor,
                        details={"issue_number": issue_number, "reason": w_reason},
                    )
                    return {
                        "acted": False,
                        "registry_changed": False,
                        "action": "noop",
                        "source_kind": source_kind,
                        "actor": actor,
                        "issue_number": issue_number,
                        "comment_url": comment_url,
                        "reply_markdown": "",
                        "add_labels": [],
                        "remove_labels": [],
                        "spec_saved_path": None,
                    }
                nl_comment = w_text
        cmd = _parse_natural_language(
            nl_comment,
            issue_title,
            linked,
            prompts_doc,
            responder_model,
            mock_agents=mock_agents,
        )

    action = (cmd.get("action") or "noop").strip().lower()
    if action == "noop":
        return {
            "acted": False,
            "registry_changed": False,
            "action": "noop",
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "reply_markdown": "",
            "add_labels": [],
            "remove_labels": [],
            "spec_saved_path": None,
        }

    if action == "help":
        return {
            "acted": True,
            "registry_changed": False,
            "action": "help",
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "reply_markdown": _help_markdown(linked),
            "add_labels": [],
            "remove_labels": [],
            "spec_saved_path": None,
        }

    if action == "status":
        return {
            "acted": True,
            "registry_changed": False,
            "action": "status",
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "reply_markdown": f"### LabWeeklyLiteratureDigest Registry Status (Issue #{issue_number})\n\n{_format_linked_table(linked)}",
            "add_labels": [],
            "remove_labels": [],
            "spec_saved_path": None,
        }

    target_hint = cmd.get("target")
    note = (cmd.get("note") or "").strip()
    rec, err = _resolve_target(target_hint, linked, all_items)
    if err == "__HINT_IS_NOTE__" and rec is not None:
        note = f"{target_hint} {note}".strip()
        err = None

    if err or rec is None:
        reply = "\n".join(
            [
                f"@{actor} — {err}",
                "",
                "#### Linked Registry Items",
                _format_linked_table(linked),
                "",
                "Tip: comment `/help` for the full command list.",
            ]
        )
        return {
            "acted": True,
            "registry_changed": False,
            "action": action,
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "reply_markdown": reply,
            "add_labels": [],
            "remove_labels": [],
            "spec_saved_path": None,
        }

    item_id = rec["item_id"]
    prev_status = rec["status"]
    req_mode = cmd.get("integration_mode")
    if req_mode is not None and req_mode not in INTEGRATION_MODES:
        return {
            "acted": True,
            "registry_changed": False,
            "action": action,
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "reply_markdown": f"@{actor} Invalid `integration_mode`: `{req_mode}`. Allowed: `{', '.join(INTEGRATION_MODES)}`.",
            "add_labels": [],
            "remove_labels": [],
            "spec_saved_path": None,
        }

    suggested_cmd = _format_suggested_slash_command(action, item_id, req_mode=req_mode, note=note)
    decision = sg.PolicyEngine.evaluate_issue_action(
        action,
        actor=actor,
        actor_permission=actor_permission,
        source_kind=source_kind,
        comment_url=comment_url,
        processed_comment_urls=processed_urls,
        suggested_command=suggested_cmd,
    )
    if not decision.allowed:
        monitor.emit(
            decision.code,
            stage="policy_engine",
            severity="warn" if decision.requires_confirmation else "error",
            actor=actor,
            details={
                "action": action,
                "item_id": item_id,
                "source_kind": source_kind,
                "actor_permission": actor_permission or "unknown",
                "reason": decision.reason,
            },
        )
        if decision.code == "DUPLICATE_EVENT":
            return {
                "acted": False,
                "registry_changed": False,
                "action": "duplicate_noop",
                "policy_code": decision.code,
                "source_kind": source_kind,
                "actor": actor,
                "issue_number": issue_number,
                "comment_url": comment_url,
                "reply_markdown": "",
                "add_labels": [],
                "remove_labels": [],
                "spec_saved_path": None,
            }
        if decision.requires_confirmation:
            confirm_reply = "\n".join(
                [
                    f"@{actor} I understood your comment as requesting `{action}` on `{item_id}`.",
                    "",
                    "For security, natural-language comments never mutate the LabWeeklyLiteratureDigest registry directly. "
                    "To confirm and execute this change, please reply with the explicit slash command:",
                    "",
                    "```",
                    decision.suggested_command,
                    "```",
                ]
            )
            return {
                "acted": True,
                "registry_changed": False,
                "action": "confirm_required",
                "policy_code": decision.code,
                "suggested_command": decision.suggested_command,
                "item_id": item_id,
                "source_kind": source_kind,
                "actor": actor,
                "issue_number": issue_number,
                "comment_url": comment_url,
                "reply_markdown": confirm_reply,
                "add_labels": [],
                "remove_labels": [],
                "spec_saved_path": None,
            }
        return {
            "acted": True,
            "registry_changed": False,
            "action": "denied",
            "policy_code": decision.code,
            "item_id": item_id,
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "reply_markdown": (
                f"@{actor} Registry mutation denied (`{decision.code}`): "
                "repository write/maintain/admin permission is required to modify LabWeeklyLiteratureDigest registry state."
            ),
            "add_labels": [],
            "remove_labels": [],
            "spec_saved_path": None,
        }

    # Handle `/mode`
    if action == "set_mode":
        if not req_mode:
            return {
                "acted": True,
                "registry_changed": False,
                "action": "set_mode",
                "source_kind": source_kind,
                "actor": actor,
                "issue_number": issue_number,
                "comment_url": comment_url,
                "reply_markdown": f"@{actor} Please specify a mode: `{', '.join(INTEGRATION_MODES)}`.",
                "add_labels": [],
                "remove_labels": [],
                "spec_saved_path": None,
            }
        target_status = "needs_kernel_rfc" if (req_mode == "kernel_rfc" and prev_status in ("shortlisted", "deferred")) else prev_status
        new_mode = req_mode
        if not skip_registry_write:
            updated = db.transition(
                item_id=item_id,
                to_status=target_status,
                actor=actor,
                action="issue_set_mode",
                integration_mode=req_mode,
                issue_number=issue_number,
                ref_url=comment_url or None,
                note=note or f"Set integration_mode={req_mode} via Issue #{issue_number}",
                force=True,
            )
            new_mode = updated["integration_mode"]
            target_status = updated["status"]
        add_labels = [STATUS_LABELS[target_status]] if target_status in STATUS_LABELS else []
        reply = (
            f"Updated `{item_id}` via @{actor}:\n"
            f"- **Integration Mode**: `{rec.get('integration_mode')}` → `{new_mode}`\n"
            f"- **Status**: `{prev_status}` → `{target_status}`\n"
            f"- **Registry**: synced to `data/harvester`"
        )
        monitor.emit(
            "MUTATION_PLANNED" if skip_registry_write else "MUTATION_EXECUTED",
            stage="issue_responder",
            severity="info",
            actor=actor,
            details={"action": "set_mode", "item_id": item_id, "target_status": target_status, "mode": new_mode},
        )
        return {
            "acted": True,
            "registry_changed": True,
            "action": "set_mode",
            "policy_code": decision.code,
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "item_id": item_id,
            "prev_status": prev_status,
            "target_status": target_status,
            "integration_mode": req_mode,
            "note": note,
            "reply_markdown": reply,
            "add_labels": add_labels,
            "remove_labels": [],
            "spec_saved_path": None,
        }

    # Standard status transitions (+ optional Spec/RFC generation)
    to_status = ACTION_TO_STATUS.get(action)
    if not to_status:
        return {
            "acted": False,
            "registry_changed": False,
            "action": action,
            "source_kind": source_kind,
            "actor": actor,
            "issue_number": issue_number,
            "comment_url": comment_url,
            "reply_markdown": "",
            "add_labels": [],
            "remove_labels": [],
            "spec_saved_path": None,
        }

    # If approve_and_spec, record approved_for_dev first so audit trail shows both steps
    if not skip_registry_write and action == "approve_and_spec" and prev_status != "approved_for_dev":
        rec = db.transition(
            item_id=item_id,
            to_status="approved_for_dev",
            actor=actor,
            action="issue_approve",
            integration_mode=req_mode,
            issue_number=issue_number,
            ref_url=comment_url or None,
            note=note or f"Approved via Issue #{issue_number}",
            force=True,
        )

    spec_saved_path: str | None = None
    spec_md = ""
    spec_kind = ""
    if action in ("spec", "approve_and_spec"):
        effective_item = dict(rec)
        if req_mode:
            effective_item["integration_mode"] = req_mode
        spec_kind, spec_md = _generate_spec_draft(
            effective_item,
            issue_body,
            note,
            capabilities_doc,
            prompts_doc,
            spec_model,
            mock_agents=mock_agents,
        )
        specs_dir.mkdir(parents=True, exist_ok=True)
        fname = _safe_spec_filename(item_id, spec_kind)
        out_spec = specs_dir / fname
        out_spec.write_text(spec_md + "\n", encoding="utf-8")
        spec_saved_path = str(out_spec)

    final_status = to_status
    final_mode = req_mode or rec.get("integration_mode", "none")
    if not skip_registry_write:
        updated = db.transition(
            item_id=item_id,
            to_status=to_status,
            actor=actor,
            action=f"issue_{action}",
            integration_mode=req_mode,
            issue_number=issue_number,
            ref_url=comment_url or None,
            note=note or f"Transitioned to {to_status} via Issue #{issue_number}",
            force=True,
        )
        final_status = updated["status"]
        final_mode = updated.get("integration_mode", "none")

    new_label = STATUS_LABELS.get(to_status)
    add_labels = [new_label] if new_label else []
    # Only remove conflicting status labels when this Issue tracks a single item
    remove_labels = [lb for lb in ALL_MANAGED_LABELS if lb != new_label] if (len(linked) <= 1 and new_label) else []

    reply_lines = [
        f"Updated `{item_id}` (by @{actor}):",
        f"- **Status**: `{prev_status}` → `{final_status}`",
        f"- **Integration Mode**: `{final_mode}`",
    ]
    if note:
        reply_lines.append(f"- **Note**: {note}")
    if spec_saved_path:
        reply_lines.append(f"- **Saved Draft**: `specs/{Path(spec_saved_path).name}` on `data/harvester`")
    reply_lines.append(f"- **Timestamp**: `{utc_now_iso()}`")

    if spec_md:
        reply_lines.extend(["", "---", "", spec_md])

    monitor.emit(
        "MUTATION_PLANNED" if skip_registry_write else "MUTATION_EXECUTED",
        stage="issue_responder",
        severity="info",
        actor=actor,
        details={"action": action, "item_id": item_id, "target_status": final_status},
    )

    return {
        "acted": True,
        "registry_changed": True,
        "action": action,
        "policy_code": decision.code,
        "source_kind": source_kind,
        "actor": actor,
        "issue_number": issue_number,
        "comment_url": comment_url,
        "item_id": item_id,
        "prev_status": prev_status,
        "target_status": final_status,
        "integration_mode": req_mode,
        "note": note,
        "reply_markdown": "\n".join(reply_lines),
        "add_labels": add_labels,
        "remove_labels": remove_labels,
        "spec_saved_path": spec_saved_path,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="LabWeeklyLiteratureDigest Event-Driven GitHub Issue Responder")
    p.add_argument("--registry-dir", required=True)
    p.add_argument("--specs-dir", default="")
    p.add_argument("--prompts", default=str(SCRIPT_DIR.parent / "docs" / "issue_responder_prompts.md"))
    p.add_argument("--capabilities", default=str(SCRIPT_DIR.parent / "docs" / "lab_weekly_literature_digest_capabilities.md"))
    p.add_argument("--issue-number", type=int, default=0)
    p.add_argument("--issue-title", default="")
    p.add_argument("--issue-body-file", default="")
    p.add_argument("--comment-body-file", default="")
    p.add_argument("--comment-body", default="")
    p.add_argument("--comment-url", default="")
    p.add_argument("--actor", default="")
    p.add_argument(
        "--actor-permission",
        default=os.environ.get("ACTOR_PERMISSION", ""),
        help="Verified GitHub collaborator permission (admin/maintain/write/read/none)",
    )
    p.add_argument("--out-plan", default="", help="Path to write response_plan.json")
    p.add_argument("--out-reply", default="", help="Path to write reply.md")
    p.add_argument("--events-out", default="", help="Optional path to write security_events.jsonl")
    p.add_argument("--skip-registry-write", action="store_true", help="Compute-only mode (do not mutate RegistryDB)")
    p.add_argument("--apply-plan", default="", help="Privileged publish mode: re-validate and apply response_plan.json")
    p.add_argument("--mock-agents", action="store_true", help="Zero-cost test mode (skip LLM calls)")
    args = p.parse_args(argv)

    if args.apply_plan:
        plan_obj = json.loads(Path(args.apply_plan).read_text(encoding="utf-8"))
        res = apply_verified_plan(
            plan=plan_obj,
            registry_dir=Path(args.registry_dir),
            actor_permission=args.actor_permission,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not args.specs_dir or not args.actor or not args.out_plan or not args.out_reply or not args.issue_number:
        p.error("--specs-dir, --issue-number, --actor, --out-plan, and --out-reply are required unless --apply-plan is used.")

    issue_body = ""
    if args.issue_body_file and Path(args.issue_body_file).exists():
        issue_body = Path(args.issue_body_file).read_text(encoding="utf-8")

    comment_body = args.comment_body
    if args.comment_body_file and Path(args.comment_body_file).exists():
        comment_body = Path(args.comment_body_file).read_text(encoding="utf-8")

    use_openai = bool(os.getenv("OPENAI_API_KEY") and (not os.getenv("GEMINI_API_KEY") or os.getenv("LLM_PROVIDER", "").lower() == "openai"))
    responder_model = os.environ.get("RESPONDER_MODEL") or os.environ.get("SEARCHER_MODEL") or ("gpt-6.2-sol" if use_openai else "gemini-helium")
    spec_model = os.environ.get("SPEC_MODEL") or os.environ.get("AUDITOR_MODEL") or ("gpt-6.2-sol" if use_openai else "gemini-4-neon")

    plan = process_comment(
        registry_dir=Path(args.registry_dir),
        specs_dir=Path(args.specs_dir),
        prompts_path=Path(args.prompts),
        capabilities_path=Path(args.capabilities),
        issue_number=args.issue_number,
        issue_title=args.issue_title,
        issue_body=issue_body,
        comment_body=comment_body,
        comment_url=args.comment_url,
        actor=args.actor,
        responder_model=responder_model,
        spec_model=spec_model,
        actor_permission=args.actor_permission,
        mock_agents=args.mock_agents,
        skip_registry_write=args.skip_registry_write,
        events_out=Path(args.events_out) if args.events_out else None,
    )

    Path(args.out_plan).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out_plan).write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    Path(args.out_reply).write_text(plan.get("reply_markdown", ""), encoding="utf-8")
    print(json.dumps({k: v for k, v in plan.items() if k != "reply_markdown"}, ensure_ascii=False, indent=2))

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write(f"acted={'true' if plan.get('acted') else 'false'}\n")
            fh.write(f"registry_changed={'true' if plan.get('registry_changed') else 'false'}\n")
            fh.write(f"action={plan.get('action', 'noop')}\n")
            fh.write(f"add_labels={','.join(plan.get('add_labels') or [])}\n")
            fh.write(f"remove_labels={','.join(plan.get('remove_labels') or [])}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
