# LabWeeklyLiteratureDigest — Installation, Initialization & Testing Guide

This guide covers setting up a clean deployment of `LabWeeklyLiteratureDigest` on GitHub Actions, configuring required private Secrets and Variables, and running both local and cloud smoke tests.

> **Security Note**: By design, this repository contains **zero production system prompts or internal defense directives**. All operational prompts, canary tokens, and API credentials must be supplied via GitHub Repository Secrets at runtime.

## 1. Prerequisites

* **Python**: 3.10+ (pure standard library; zero third-party `pip` dependencies required)

* **GitHub Repository**: Actions enabled

* **LLM API Key**: Gemini API key (`GEMINI_API_KEY`) and/or an OpenAI-compatible API key (`OPENAI_API_KEY`)

## 2. Repository Initialization & Actions Permissions

1. **Push the repository to `main`**:

   ```
   git init -b main
   git add -A
   git commit -m "chore: initial LabWeeklyLiteratureDigest backend"
   git remote add origin https://github.com/<your-username>/<repo-name>.git
   git push -u origin main
   
   
   ```

2. **Configure least-privilege Actions permissions**:

   * Go to **Settings → Actions → General**

   * Under **Actions permissions**, select **Allow all actions and reusable workflows**

   * Under **Workflow permissions**, keep **Read repository contents and packages permissions** (least-privilege default) and click **Save**. Each workflow explicitly declares `permissions: contents: read` at the top level and grants `contents: write` / `issues: write` **only** to its isolated, zero-LLM-secret `publish-*` job.

   * **Security Controls Active by Default**:
     * **Two-job privilege separation**: Untrusted ingestion and LLM inference run in read-only jobs; only validated structured artifacts cross into scoped publish jobs.
     * **Live collaborator permission check (fail-closed)**: `issue_responder.yml` verifies live GitHub repository permissions (`admin` / `maintain` / `write`) via API before allowing any registry mutation.
     * **Natural-language confirmation boundary**: Natural-language comments never mutate `registry/` directly—the bot replies with an explicit slash command (e.g. `/approve ...`) for maintainer confirmation.

## 3. Configure GitHub Repository Secrets

Navigate to **Settings → Secrets and variables → Actions → Secrets** and add the following secrets. In live mode, missing required secrets fail closed by design.

| Secret Name | Required | Purpose | 
| ----- | ----- | ----- | 
| `GEMINI_API_KEY` | Yes\* | Primary Gemini API key (\*or provide `OPENAI_API_KEY`) | 
| `OPENAI_API_KEY` | Optional | OpenAI / OpenAI-compatible API key (if not using Gemini) | 
| `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN` | Yes | High-entropy private random string used for outbound prompt-leak detection | 
| `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | Yes | Private instruction-hierarchy & schema-discipline directive appended to agent system prompts (supports `{role}` and `{delimiter_tag}` placeholders) | 
| `WATCHDOG_SYSTEM_PROMPT` | Yes (if Watchdog enabled) | Private fact-canonicalization prompt for the content-sanitization Watchdog | 
| `WATCHDOG_API_KEY` | Optional | Dedicated API key for Watchdog; falls back to `GEMINI_API_KEY` or `OPENAI_API_KEY` if unset | 
| `SEARCHER_SYSTEM_PROMPT` | Yes | Private system prompt for Literature Searcher (`run_triage_pipeline.py`) | 
| `AUDITOR_SYSTEM_PROMPT` | Yes | Private system prompt for Literature Auditor (`run_triage_pipeline.py`) | 
| `VENDOR_TRIAGE_PROMPTS` | Yes | Private multi-step prompt specification for `run_vendor_triage.py` | 
| `ISSUE_RESPONDER_PROMPTS` | Yes (for NL/spec) | Private prompt specification for natural-language & `/spec` handling in `issue_responder.py` | 

## 4. Configure GitHub Repository Variables

Navigate to **Settings → Secrets and variables → Actions → Variables** and configure:

| Variable Name | Recommended Value | Description | 
| ----- | ----- | ----- | 
| `WATCHDOG_ENABLED` | `1` | Enable Watchdog content canonicalization middleware | 
| `WATCHDOG_REQUIRED` | `1` | Fail closed if Watchdog is enabled without valid credentials | 
| `WATCHDOG_PROVIDER` | `gemini` | Watchdog API provider (`gemini` or `openai`) | 
| `WATCHDOG_MODEL` | `gemini-helium` / `gpt-6.2-sol` | Provider-specific default |
| `MAX_OUTPUT_TOKENS` | `4096` | Hard upper bound on per-call LLM output tokens | 
| `SEARCHER_MODEL` | *(optional)* | Override default Searcher model | 
| `AUDITOR_MODEL` | *(optional)* | Override default Auditor model | 
| `SEARCHER_THINKING_LEVEL` | `medium` | Reasoning effort for Searcher (`low` / `medium` / `high`) | 
| `AUDITOR_THINKING_LEVEL` | `medium` | Reasoning effort for Auditor (`low` / `medium` / `high`) | 
| `GOOGLE_SEARCH_MODE` | `proxy` | Step-3 rebuttal verification mode (`proxy` for Tier-1 EuropePMC proxy, `rebuttal` for Gemini search, `off` for offline) | 

## 5. Local Testing (0 API Cost)

Run the built-in syntax check and unit/end-to-end mock test suite before pushing changes:

```
# 1. Verify all Python scripts compile cleanly
python3 -m py_compile scripts/*.py tests/*.py

# 2. Run security-gate unit tests and mock end-to-end pipeline smoke tests
python3 -m unittest tests/test_security_gates.py -v


```

All tests run locally with zero network calls and zero LLM tokens, verifying:

* Ingress static sanitization, rate-limiting, deduplication, and domain gating

* Fail-closed behavior when required Secrets are absent

* End-to-end mock runs of `harvest_vendors.py`, `run_vendor_triage.py`, and `run_triage_pipeline.py`

## 6. GitHub Actions First-Run Smoke Test Sequence

Open the **Actions** tab and trigger the workflows manually (**Run workflow**) in the following order:

### Step 1 — Zero-Cost Pipeline Smoke Test (`LabWeeklyLiteratureDigest Vendor Tool Watch`)

* `dry_run`: `true`

* `mock_vendors`: `true`

* `mock_agents`: `true`

* `open_issue`: `false`

**Expected result**: Workflow turns green, confirms Python environment, Actions permissions, and `data/harvester` orphan-branch initialization.

### Step 2 — Live Watchdog & Secrets Verification (`LabWeeklyLiteratureDigest Vendor Tool Watch`)

* `dry_run`: `true`

* `mock_vendors`: `true` *(uses built-in mock items to minimize token cost)*

* `mock_agents`: `false`

* `open_issue`: `false`

* `max_pitches`: `3`

**Expected result**: Validates `WATCHDOG_*`, `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET`, `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN`, `VENDOR_TRIAGE_PROMPTS`, and structured output validation end-to-end.

### Step 3 — Initialize `data/harvester` & Test Literature Pipeline

1. Run **`LabWeeklyLiteratureDigest Harvester`** with `dry_run: false` and `days: 3`.

   * Creates the isolated `data/harvester` branch and writes `candidates/latest.jsonl`.

2. Run **`LabWeeklyLiteratureDigest Triage & Digest`** with:

   * `dry_run`: `true`, `force`: `true`, `mock_agents`: `false`, `open_issue`: `false`

   * `max_candidates`: `10`, `max_pitches`: `3`, `max_shortlist`: `3`

### Step 4 — Verify Issue Responder (`LabWeeklyLiteratureDigest Issue Responder`)

* Trigger **`LabWeeklyLiteratureDigest Issue Responder`** via `workflow_dispatch` with `comment_body: "/status"`, `dry_run: true`, `mock_agents: true`.

Once all four checks pass, scheduled runs will execute automatically (Monday UTC 02:00 for Literature Harvester → Triage; Tuesday UTC 02:00 for Vendor Tool Watch).

## 7. Common Troubleshooting

| Symptom | Likely Cause | Fix | 
| ----- | ----- | ----- | 
| `RuntimeError: WATCHDOG_REQUIRED=1 is set, but ... missing` | `WATCHDOG_PROVIDER` is not set to `gemini` or `openai`, or the corresponding API key is empty | Set `WATCHDOG_PROVIDER` to `gemini` (or `openai`) and verify `GEMINI_API_KEY` / `WATCHDOG_API_KEY` | 
| `RuntimeError: Missing required private prompt Secret '...'` | Required prompt Secret not configured in Actions Secrets | Add the named Secret under **Settings → Secrets and variables → Actions → Secrets** | 
| `watchdog_api_error: HTTP 400` | Incompatible parameters | Check the provider, model ID and thinking settings |
| `403` on pushing `data/harvester` or opening Issues | Workflow token lacks write scope | Enable **Read and write permissions** under **Settings → Actions → General** | 
