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
- `scripts/fetch_candidates.py`: 5-source literature harvester (pure Python stdlib).
- `config/harvester_config.json`: 30 target journals, API queries, positive wet-lab keywords, and exclusion rules.
- `scripts/housekeeper.py`: Rolling retention and cache/log cleanup script.
- `scripts/validate_triage.py`: 4-stage schema, Study Section scoring, and word-count validator + `digest.md` renderer.
- `scripts/fetch_methods.py`: Deterministic Europe PMC OA full-text XML Methods extractor.
- `scripts/run_triage_pipeline.py`: Adversarial Triage orchestrator (supports Gemini / OpenAI-compatible APIs and thinking levels).
- `scripts/run_deep_audit.py`: Deep Audit full-text reviewer (built-in local directory and Dropbox REST API v2 adapters).
- `scripts/lab_weekly_literature_digest_security_gates.py`: L1-L5 multi-agent security gate module (fail-closed Secret loading, Watchdog, canary, and proxy enforcement).
- `docs/pipeline_guide.md`: This guide.

### `data/harvester` Branch (Maintained by Actions)
- `candidates/latest.jsonl` (plus `.md`/`.csv`, `seen_keys.txt`): Latest candidate pool and historical dedup keys.
- `triage/reviewed_papers.json`: Unified reviewed-paper ledger (tracks `stage2a_reviewed` and `stage2b_reviewed` status, scores, and outcomes by normalized DOI/title hash to prevent redundant token spend).
- `triage/last_triaged_sha256.txt`: SHA-256 hash of the last triaged `latest.jsonl` (skips with 0 tokens if unchanged).
- `triage/latest_digest.md` & `triage/<YYYY-Www_YYYYMMDD>/`: Archived `01..04.json` and `digest.md` per run.

## 3. GitHub Repository Configuration

### 3.1 Actions Permissions
Go to **Settings -> Actions -> General -> Workflow permissions**:
- Keep **Read repository contents and packages permissions**. Publishing jobs and the deterministic paper feedback job request write permissions.

### 3.2 API Keys & Prompts (Repository Secrets)
Go to **Settings -> Secrets and variables -> Actions -> Secrets**:

| Secret Name | Requirement | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | Either required (recommended) | Google AI Studio API key (`AIza...`). Paid billing required for `gemini-4-neon`. |
| `OPENAI_API_KEY` | Either required | API key for OpenAI / OpenRouter / DeepSeek or other OpenAI-compatible endpoints. |
| `NCBI_API_KEY` | Optional | Increases PubMed rate limits. |
| `DROPBOX_REFRESH_TOKEN` | Deep Audit | Long-lived Dropbox OAuth2 refresh token (used with `DROPBOX_APP_KEY` and `DROPBOX_APP_SECRET`). |
| `SEARCHER_SYSTEM_PROMPT` / `AUDITOR_SYSTEM_PROMPT` / `VENDOR_TRIAGE_PROMPTS` / `WATCHDOG_SYSTEM_PROMPT` / `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN` / `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | Required in live runs | Fail-closed role prompts and security defense secrets (see `README.md` for full setup). |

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
- **After a successful default-branch publication with matching run ID and attempt**: `literature_triage.yml` reads `latest.jsonl`, skips papers already in `reviewed_papers.json`, runs the 4-stage adversarial review, and opens a `triage-digest` Issue.

### 4.2 Manual Triggers
1. **Actions -> LabWeeklyLiteratureDigest Harvester -> Run workflow**:
   - Check `dry_run: true` for testing; uncheck `dry_run` to commit to `data/harvester`.
2. **Actions -> LabWeeklyLiteratureDigest Triage & Digest -> Run workflow**:
   - Supports per-run overrides for `searcher_model`, `auditor_model`, `searcher_thinking`, `auditor_thinking`, `max_shortlist`, `force`, and `dry_run`.

## 5. Deep Audit Full-Text Review

Name files with either the `pitchId` (e.g., `pitch_04_SMITH.pdf`) or a DOI fragment (e.g., `10.1021_acs.analchem.6c06310.pdf`) to auto-link `01_pitches.json` and `Q1..Q3` critiques; unmatched PDFs are also supported for standalone review.

Live Deep Audit requires a trusted GitHub Actions job mapping the two shared role prompts, defensive directive, canary and provider credentials from Secrets. The role secrets must cover the `deep_extract` and `deep_audit` stages. This repository does not schedule Deep Audit. Local and Dropbox refer to the document source available to the runner. Neither source provides prompts. Confirm that the model provider may receive document content before using this mode.

> PDF parsing uses `pypdf` when installed and falls back to `pdftotext` (`poppler-utils`); `.md`, `.txt`, and `.xml` files are also supported directly.

## 6. Hard Gates & Troubleshooting

### 6.1 Built-In Hard Gates (`validate_triage.py`)
- **Review criteria** are configured in the role Secrets. The validator checks structure and limits.
- **Word Limits**: Pitch `summary <= 300`, Critique `<= 150`, Rebuttal `<= 200`, Verdict `rationale <= 100`.
- **Shortlist Cap**: Default `shortlisted <= 10` in the workflow (adjustable via `--max-shortlist`).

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

## 7. Human paper feedback

The workflow `.github/workflows/issue_responder.yml` runs `scripts/issue_responder.py` on newly created Issue comments. Install it on the default branch. It shares the data-branch write queue with report publishing. The responder uses no model API keys or prompt secrets. Follow the [vault setup](../README.md#feedback) before recording votes or requesting status.

Only GitHub Actions reports carrying `triage-digest` or `weekly-digest` are supported. The personal repository owner is allowed by default. Add trusted reviewers by numeric GitHub account ID in `PAPER_FEEDBACK_REVIEWERS`, separated by commas. On an organization repository, explicitly add the human reviewer IDs. The job checks current write permission and confirms the original comment still matches GitHub before applying changes.

| Command | Effect |
| --- | --- |
| `approve #1` | Mark the first displayed paper positive |
| `reject #2 -- optional reason` | Mark the second paper negative and save a reason |
| `defer #3` | Mark a judgment pending and exclude it from the active export |
| `clear #1` | Withdraw your current judgment while preserving its history |
| `status` or `status #2` | Show your current judgments across reports for the displayed papers |
| `help` | Show usage |

Use a new comment for changes. Each command may start with `/`. Up to 50 decisions may be submitted together, one per line. Optional reasons follow ` -- ` and are limited to 500 characters. Invalid numbers, malformed commands or repeated papers reject the entire batch. A comment ID can only add one batch. Use read-only commands separately.

The following files live only on `data/harvester`.

- `feedback/issues/<issue-number>.json` freezes the displayed paper order, source identities, model decisions and scores with a fingerprint of the Issue body. A later same-day report cannot silently reassign the numbers. Old reports need a matching archive with structured pitches and verdicts. Modified or unresolvable reports should be republished before collecting feedback.
- `feedback/encrypted/<comment-id>.json.age` stores one encrypted decision batch per comment. The latest creation time and comment ID determine each reviewer's decision for each paper. A paper is identified by DOI, then PMID, then normalized title.
- `feedback/current.jsonl.age` contains the encrypted current positive and negative votes. The responder verifies this export against the event archive. A manual run of Literature Issue Feedback migrates the legacy JSONL files on the data branch. Earlier commits and comments remain readable to anyone with access.

### Private adjustment and trust boundaries

The repository variable `MEMORY_ADJUSTMENT_ENABLED` defaults to off. The responder remains independent of this switch. It reads the archive in `feedback-vault` and returns only the requester's status labels. Comments, replies, paper numbers and report order are visible to Issue readers.

With adjustment enabled, separate GitHub-hosted jobs run for each non-mock review.

1. A feedback job uses `FEEDBACK_PRIVATE_KEY` to read current decisions. For journals with at least three active votes, the signal is (positive count − negative count) / (total count + 4). Only this map is encrypted to `PREFERENCE_PUBLIC_KEY` for the preference jobs. Reasons, reviewer IDs and paper histories stay in the feedback job.
2. A selection job in `preference-vault` uses `PREFERENCE_PRIVATE_KEY` to read the signal and optional `config/preferences.json.age`. The sum of matched topic weights, journal weight and weighted journal signal is limited to [−1, 1]. The highest scores fill the pool except for the configured share of random picks, rounded down. The output contains a source digest and sorted paper fingerprints.
3. The review job receives no vault credentials. It exports allowlisted input files, checks the batch, shuffles the selected papers and sends only approved paper fields into the current review. Model prompts and stage context never include the decrypted profile, votes or signals.
4. After review, a separate preference job adds the affinity to the final score or a weighted mean of the four rubric scores. Existing decision groups and tie-breakers are preserved. Only ordered pitch IDs leave that job. Publishing verifies a complete permutation and renders Markdown and HTML with the same order. Original verdicts and scores remain unchanged.

Restrict each environment to the default branch and review changes to trusted code. Keep credentials in their respective environments. The ciphertext protects stored content. It cannot prevent inferences from the selection and ordering, hide Issue comments or protect against malicious changes to authorized workflow code. A failed vault step blocks the adjusted run. To disable adjustment explicitly, set the variable to `false`.
