"""Nonfunctional sentinels for offline pipeline tests."""
import json
import os
import unittest
from unittest.mock import patch

SETTINGS = {
    "GITHUB_ACTIONS": "true",
    "LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN": "fixture-canary-token",
    "SEARCHER_SYSTEM_PROMPT": "fixture-searcher",
    "AUDITOR_SYSTEM_PROMPT": "fixture-auditor",
    "LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET": "fixture-{role}-{delimiter_tag}",
    "DIGEST_STAGE_PROMPTS": json.dumps({k: "fixture-" + k for k in ("pitch", "critique", "rebuttal", "verdict")}),
}


def install_test_settings():
    fixture = patch.dict(os.environ, SETTINGS)
    fixture.start()
    unittest.addModuleCleanup(fixture.stop)
