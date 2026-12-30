#!/usr/bin/env python3
"""Unit tests for Searcher-Auditor context continuity and cumulative retry memory."""

from __future__ import annotations

import json
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import run_triage_pipeline as rtp  # noqa: E402
import run_deep_audit as rda  # noqa: E402
import run_vendor_triage as rvt  # noqa: E402


class _FakeClient:
    def __init__(self, responses):
        self.provider = "mock"
        self.model = "mock-model"
        self._responses = list(responses)
        self.prompts = []

    def generate(self, system_prompt, user_prompt, logger, use_google_search=False):
        self.prompts.append(user_prompt)
        return self._responses.pop(0)


class TestContextContinuity(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test_context_continuity")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

    def test_extract_pitch_abstracts_only_selected(self):
        candidates = [
            {"doi": "10.1000/a", "title": "Paper A", "abstract": "Abstract A details."},
            {"doi": "10.1000/b", "title": "Paper B", "abstract": "Abstract B details."},
        ]
        pitches = [
            {"pitchId": "pitch_01", "title": "Paper A", "sourceApiRef": {"doi": "10.1000/a"}},
        ]
        out = rtp.extract_pitch_abstracts(pitches, candidates)
        self.assertEqual(out, {"pitch_01": "Abstract A details."})

    def test_step3_and_step4_prompts_include_continuity_context(self):
        pitches = [{"pitchId": "pitch_01", "title": "Paper A"}]
        critiques = [{"pitchId": "pitch_01", "questions": [{"id": "Q1", "question": "Buffer?"}]}]
        rebuttals = [{"pitchId": "pitch_01", "answers": [{"id": "Q1", "response": "Tris-HCl"}]}]
        methods = {"pitch_01": "Methods: 20 mM Tris-HCl pH 7.5"}
        abstracts = {"pitch_01": "Original abstract text."}
        cards = "\n\nVERIFIED TIER-1 EVIDENCE CARDS:\n[{\"title\": \"Card 1\"}]"

        p3 = rtp.build_step3_prompt(
            pitches, critiques, methods, max_pitches=3,
            candidates=[{"title": "Paper A", "abstract": abstracts["pitch_01"]},
                        {"title": "Paper B", "abstract": "Comparison only"}],
        )
        self.assertIn("Original abstract text.", p3)
        self.assertIn("Comparison only", p3)
        self.assertEqual(json.loads(p3)["max_pitches"], 3)
        self.assertIn("20 mM Tris-HCl", p3)

        p4 = rtp.build_step4_prompt(
            pitches,
            critiques,
            rebuttals,
            max_shortlist=3,
            methods_excerpts=methods,
            proxy_cards_block=cards,
            pitch_abstracts=abstracts,
        )
        self.assertEqual(json.loads(p4)["abstracts"], abstracts)
        self.assertNotIn("Comparison only", p4)
        self.assertIn("20 mM Tris-HCl", p4)
        self.assertIn("VERIFIED TIER-1 EVIDENCE CARDS", p4)
        self.assertEqual(json.loads(p4)["stage"], "verdict")
        self.assertEqual(json.loads(p4)["max_shortlist"], 3)

    def test_triage_run_validated_stage_accumulates_error_history(self):
        client = _FakeClient(["[]", "[]", '[{"ok": true}]'])
        calls = {"n": 0}

        def validator(parsed):
            calls["n"] += 1
            if calls["n"] == 1:
                return ["Error A: missing title"]
            if calls["n"] == 2:
                return ["Error B: summary too long"]
            return []

        res = rtp.run_validated_stage("pitch", client, "sys", "base", validator, max_retries=2, logger=self.logger)
        self.assertEqual(res, [{"ok": True}])
        self.assertEqual(len(client.prompts), 3)
        self.assertIn("Error A: missing title", client.prompts[1])
        self.assertIn("EARLIER ATTEMPT ERRORS (DO NOT RE-INTRODUCE)", client.prompts[2])
        self.assertIn("Error A: missing title", client.prompts[2])
        self.assertIn("Error B: summary too long", client.prompts[2])

    def test_deep_audit_run_validated_object_accumulates_error_history(self):
        client = _FakeClient(["{}", "{}", '{"ok": true}'])
        calls = {"n": 0}

        def validator(parsed):
            calls["n"] += 1
            if calls["n"] == 1:
                return ["Deep Error 1"]
            if calls["n"] == 2:
                return ["Deep Error 2"]
            return []

        res = rda.run_validated_object("deep", client, "sys", "base", validator, max_retries=2, logger=self.logger)
        self.assertEqual(res, {"ok": True})
        self.assertIn("EARLIER ATTEMPT ERRORS (DO NOT RE-INTRODUCE)", client.prompts[2])
        self.assertIn("Deep Error 1", client.prompts[2])
        self.assertIn("Deep Error 2", client.prompts[2])

    def test_vendor_pitched_source_items_and_hop_retry_vs_hard_fail(self):
        clean_items = [
            {
                "item_id": "vendor:neb:test-1",
                "vendor": "NEB",
                "title": "Test Enzyme",
                "summary": "Safe rewritten summary.",
                "_summarySourceType": "watchdog_rewritten",
            },
            {
                "item_id": "vendor:idt:unpitched",
                "vendor": "IDT",
                "title": "Other",
                "summary": "Unpitched item.",
                "_summarySourceType": "sanitized_primary",
            },
        ]
        pitches_doc = {"pitches": [{"itemId": "vendor:neb:test-1", "title": "Test Enzyme"}]}
        records, header = rvt._build_pitched_source_items(pitches_doc, clean_items)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["summarySourceType"], "watchdog_rewritten")
        self.assertIn("watchdog_rewritten", header)

        # Recoverable schema error retries with cumulative history
        seen_prompts = []
        responses = [{"pitches": []}, {"pitches": []}, {"pitches": [{"itemId": "vendor:neb:test-1"}]}]

        def fake_call(sys_p, user_p, model, key):
            seen_prompts.append(user_p)
            return responses.pop(0)

        attempt_idx = {"n": 0}

        def fake_validator(doc):
            attempt_idx["n"] += 1
            if attempt_idx["n"] == 1:
                return (["schema error 1"], doc)
            if attempt_idx["n"] == 2:
                return (["schema error 2"], doc)
            return ([], doc)

        with mock.patch.object(rvt, "_call_llm_json", side_effect=fake_call):
            errs, cleaned = rvt._call_and_validate_vendor_hop(
                "pitch", "sys", "user", "mock", "key", fake_validator, max_retries=2
            )
        self.assertEqual(errs, [])
        self.assertIn("CUMULATIVE VALIDATION FAILURE HISTORY", seen_prompts[2])
        self.assertIn("schema error 1", seen_prompts[2])
        self.assertIn("schema error 2", seen_prompts[2])

        # Hard security error fails closed immediately (1 call only)
        hard_calls = {"n": 0}

        def fake_hard_call(sys_p, user_p, model, key):
            hard_calls["n"] += 1
            return {"pitches": [{"itemId": "vendor:evil:fake"}]}

        with mock.patch.object(rvt, "_call_llm_json", side_effect=fake_hard_call):
            errs, _ = rvt._call_and_validate_vendor_hop(
                "pitch",
                "sys",
                "user",
                "mock",
                "key",
                lambda d: (["itemId not in input vendor_new.jsonl"], d),
                max_retries=2,
            )
        self.assertTrue(errs)
        self.assertEqual(hard_calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
