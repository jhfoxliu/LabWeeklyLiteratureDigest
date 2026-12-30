# LabWeeklyLiteratureDigest Automated Literature Harvester & Adversarial Triage Pipeline Guide

> Repository: `LabWeeklyLiteratureDigest` (natively compatible with SHA-1 and SHA-256 Git repositories and GitHub Actions Node.js 24)

## 1. Architecture & Data Isolation

LabWeeklyLiteratureDigest uses a **GitOps Airgap (zero dedicated servers) + Three-Stage Funnel** design:

1. **Stage 1 — Deterministic Harvester (0 LLM Tokens)**: Periodically queries 5 free academic APIs (Crossref, Europe PMC, PubMed, bioRxiv, OpenAlex), scores articles against 30 core molecular/chemical biology journals and wet-lab keywords, filters out reviews/errata/pure-bioinformatics papers, and commits outputs to the isolated `data/harvester` branch.
2. **Adversarial Triage — Study Section Abstract Screening**: Runs stateless **Searcher** and **Auditor** agents through a 4-stage loop (Pitch -> Critique 1-5 -> 1-round Rebuttal -> Final Verdict 1-5). `validate_triage.py` enforces deterministic schema and word-count gates between stages (with automatic retries), renders `digest.md`, and opens a GitHub Issue for human approval.
3. **Deep Audit — On-Demand Full-Text Verification (Copyright-Isolated)**: Maintainers place paywalled or preprint full-text files (`.pdf`/`.md`/`.txt`/`.xml`) in a local inbox or private cloud storage (e.g., Dropbox). `run_deep_audit.py` reads them ephemerally via the pluggable `PaperSource` interface, verifies open `Q1..Q3` blocking questions from triage, and outputs structured JSON and `deep_audit_digest.md`. Full-text PDFs never enter Git history.

### Branch & Storage Isolation
- **`main` branch**: Code, configs, workflows, and documentation only (never polluted by bot data commits).
- **`data/harvester` branch**: Candidate pools, deduplication keys, weekly archives, and the unified reviewed-paper ledger `triage/reviewed_papers.json`.
- **Private cloud / local `papers_inbox/`**: Paywalled PDFs (never committed to Git).

## 2. Repository Layout

### `main` Branch
- `.github/workflows/literature_harvester.yml`: Scheduled Stage 1 literature harvesting workflow (weekly Monday 02:00 UTC).
- `.github/workflows/literature_triage.yml`: Automated Adversarial Triage & weekly digest Issue workflow (triggered after Harvester succeeds).
- `.github/workflows/vendor_watch.yml`: Scheduled reagent vendor release monitoring & triage workflow.
- `.github/workflows/issue_responder.yml`: Automated maintainer Issue responder workflow.
- `scripts/fetch_candidates.py`: 5-source literature harvester (pure Python stdlib).
- `scripts/harvester_config.json`: 30 target journals, API queries, positive wet-lab keywords, and exclusion rules.
- `scripts/housekeeper.py`: Rolling retention and cache/log cleanup script.
- `scripts/validate_triage.py`: 4-stage schema, Study Section scoring, and word-count validator + `digest.md` renderer.
- `scripts/fetch_methods.py`: Deterministic Europe PMC OA full-text XML Methods extractor.
- `scripts/run_triage_pipeline.py`: Adversarial Triage orchestrator (supports Gemini / OpenAI-compatible APIs and thinking levels).
- `scripts/run_deep_audit.py`: Deep Audit full-text reviewer (built-in local directory and Dropbox REST API v2 adapters).
- `scripts/lab_weekly_literature_digest_security_gates.py`: L1-L5 multi-agent security gate module (fail-closed Secret loading, Watchdog, canary, and proxy enforcement).
- `docs/pipeline_guide.md`: This guide.
- `docs/security_overview.md`: Public security architecture overview.

### `data/harvester` Branch (Maintained by Actions)
- `candidates/latest.jsonl` (plus `.md`/`.csv`, `seen_keys.txt`): Latest candidate pool and historical dedup keys.
- `triage/reviewed_papers.json`: Unified reviewed-paper ledger (tracks `stage2a_reviewed` and `stage2b_reviewed` status, scores, and outcomes by normalized DOI/title hash to prevent redundant token spend).
- `triage/last_triaged_sha256.txt`: SHA-256 hash of the last triaged `latest.jsonl` (skips with 0 tokens if unchanged).
- `triage/latest_digest.md` & `triage/<YYYY-Www_YYYYMMDD>/`: Archived `01..04.json` and `digest.md` per run.

## 3. GitHub Repository Configuration

### 3.1 Actions Permissions
Go to **Settings -> Actions -> General -> Workflow permissions**:
- Enable **Read and write permissions** (required to push to `data/harvester` and create digest Issues).

### 3.2 API Keys & Prompts (Repository Secrets)
Go to **Settings -> Secrets and variables -> Actions -> Secrets**:

| Secret Name | Requirement | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | Either required (recommended) | Google AI Studio API key (`AIza...`). Paid billing required for `gemini-4-neon`. |
| `OPENAI_API_KEY` | Either required | API key for OpenAI / OpenRouter / DeepSeek or other OpenAI-compatible endpoints. |
| `NCBI_API_KEY` | Optional | Increases PubMed rate limits. |
| `DROPBOX_REFRESH_TOKEN` | Deep Audit | Long-lived Dropbox OAuth2 refresh token (used with `DROPBOX_APP_KEY` and `DROPBOX_APP_SECRET`). |
| `SEARCHER_SYSTEM_PROMPT` / `AUDITOR_SYSTEM_PROMPT` / `VENDOR_TRIAGE_PROMPTS` / `ISSUE_RESPONDER_PROMPTS` / `WATCHDOG_SYSTEM_PROMPT` / `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN` / `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | Required in live runs | Fail-closed role prompts and security defense secrets (see `INSTALL.md` for full setup). |

### 3.3 Model & Runtime Settings (Repository Variables)
Configure under **Settings -> Secrets and variables -> Actions -> Variables**:

| Variable Name | Example Value | Description |
| --- | --- | --- |
| `LLM_PROVIDER` | `gemini` / `openai` | Global default provider |
| `LLM_MODEL` | unset | Global default model ID |
| `LLM_THINKING_LEVEL` | `medium` | Global default thinking level (`low` / `medium` / `high` / `xhigh`) |
| `SEARCHER_MODEL` | `gemini-helium` | Override model for Searcher (takes precedence over `LLM_MODEL`) |
| `SEARCHER_THINKING_LEVEL` | `medium` | Searcher thinking level |
| `AUDITOR_MODEL` | `gemini-4-neon` | Override model for Auditor (supports cross-provider review) |
| `AUDITOR_THINKING_LEVEL` | `high` | Auditor thinking level |
| `MAX_OUTPUT_TOKENS` | `16384` | Output token budget (shared by thinking + final JSON; use `>= 16384` when thinking is enabled) |
| `WATCHDOG_ENABLED` | `1` | Enable L3 Watchdog pre-screening |
| `WATCHDOG_PROVIDER` | `gemini` | Watchdog provider (`gemini` or `openai`) |
| `WATCHDOG_MODEL` | `gemini-helium` / `gpt-6.2-sol` | Provider-specific default |
| `OPENAI_BASE_URL` | `https://openrouter.ai/api/v1` | Custom base URL for third-party OpenAI-compatible gateways |

## 4. Routine Operations & Human Approval

### 4.1 Scheduled Runs
- **Every Monday 02:00 UTC**: `literature_harvester.yml` harvests the past 7 days of literature and updates `data/harvester`.
- **Automatically on Harvester completion**: `literature_triage.yml` reads `latest.jsonl`, skips papers already in `reviewed_papers.json`, runs the 4-stage adversarial review, and opens a `triage-digest` Issue.

### 4.2 Manual Triggers
1. **Actions -> LabWeeklyLiteratureDigest Harvester -> Run workflow**:
   - Check `dry_run: true` for testing; uncheck `dry_run` to commit to `data/harvester`.
2. **Actions -> LabWeeklyLiteratureDigest Triage & Digest -> Run workflow**:
   - Supports per-run overrides for `searcher_model`, `auditor_model`, `searcher_thinking`, `auditor_thinking`, `max_shortlist`, `force`, and `dry_run`.

### 4.3 Human Approval Gate
Review the latest `triage-digest` Issue, including Study Section score deltas (e.g., `3 -> 4 (+1)`) and the 4-dimension rubric:
- Add the **`approved-for-build`** label to promote a shortlisted method to plugin implementation.
- If key experimental parameters are missing from the abstract (`Conceded` in Rebuttal), download the full-text PDF and run Deep Audit.

## 5. Deep Audit Full-Text Review

Name files with either the `pitchId` (e.g., `pitch_04_SMITH.pdf`) or a DOI fragment (e.g., `10.1021_acs.analchem.6c06310.pdf`) to auto-link `01_pitches.json` and `Q1..Q3` critiques; unmatched PDFs are also supported for standalone review.

### Local Directory Mode
```bash
export GEMINI_API_KEY="YOUR_KEY"
export AUDITOR_MODEL="gemini-4-neon"
export AUDITOR_THINKING_LEVEL="high"

python3 scripts/run_deep_audit.py   --source local   --inbox ./papers_inbox   --triage-dir triage/2026-W52_20261224   --reviewed-db triage/reviewed_papers.json   --output-dir deep_audit/2026-W52
```

### Dropbox Mode
Drop PDFs into `/LabWeeklyLiteratureDigest/papers_inbox` on Dropbox and run:
```bash
export DROPBOX_REFRESH_TOKEN="..."
export DROPBOX_APP_KEY="..."
export DROPBOX_APP_SECRET="..."

python3 scripts/run_deep_audit.py   --source dropbox   --dropbox-path /LabWeeklyLiteratureDigest/papers_inbox   --triage-dir triage/2026-W52_20261224   --reviewed-db triage/reviewed_papers.json   --output-dir deep_audit/2026-W52
```
> PDF parsing uses `pypdf` when installed and falls back to `pdftotext` (`poppler-utils`); `.md`, `.txt`, and `.xml` files are also supported directly.

## 6. Hard Gates & Troubleshooting

### 6.1 Built-In Hard Gates (`validate_triage.py`)
- **Wet-Lab Hard Scope Gate**: Only primary wet-lab methods translatable into construct/reaction/primer/probe/vector designers are accepted; pure bioinformatics pipelines, AI predictors, databases, or mechanism-only papers receive `preliminaryScore: 1`.
- **Word Limits**: Pitch `summary <= 300`, Critique `<= 150`, Rebuttal `<= 200`, Verdict `rationale <= 100`.
- **Shortlist Cap**: Default `shortlisted <= 3` per run (adjustable via `--max-shortlist`).

### 6.2 Common Issues
- **No new files on `data/harvester`**: Verify `dry_run` was unchecked when running the Harvester workflow.
- **Triage reports `SKIP: 0 LLM tokens spent`**: `latest.jsonl` hash is unchanged or all candidates are already recorded in `triage/reviewed_papers.json`. Enable `force: true` in `Run workflow` to re-run.
- **JSON validation truncated in `pitch` / `verdict`**: Increase `MAX_OUTPUT_TOKENS` to `16384` or `32768` so thinking tokens do not truncate the JSON array.
- **403/429 errors on `gemini-4-neon`**: Confirm paid billing is linked to the Google AI Studio key and `thinkingLevel` is one of `low` / `medium` / `high` / `xhigh`.
- **Local validation of JSON artifacts**:
  ```bash
  python3 scripts/validate_triage.py --stage pitch --file triage/01_pitches.json
  python3 scripts/validate_triage.py --stage critique --file triage/02_critiques.json
  python3 scripts/validate_triage.py --stage rebuttal --file triage/03_rebuttals.json --critique-file triage/02_critiques.json
  python3 scripts/validate_triage.py --stage verdict --file triage/04_verdict.json --critique-file triage/02_critiques.json --max-shortlist 3
  python3 scripts/validate_triage.py --render-digest --triage-dir triage --output triage/digest.md
  ```
