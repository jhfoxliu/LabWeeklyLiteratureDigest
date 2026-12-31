# LabWeeklyLiteratureDigest

Publish a weekly literature digest to GitHub Issues and optional email. The Harvester collects recent papers. The Searcher nominates papers and answers questions from the Auditor, who reviews the evidence and issues a final verdict.

**Follow the four steps below to publish your first digest.** Every harvest automatically triggers **LabWeeklyLiteratureDigest Independent Review** (`literature_digest.yml`). No separate server is required.

[Setup](#setup) · [Optional features](#options) · [Paper feedback](#feedback) · [Memory mode](#memory) · [Settings reference](#reference) · [Prompt output formats](#schemas) · [Troubleshooting](#troubleshooting)

<a id="setup"></a>
## 1. Set up your first digest

### Step 1. Enable GitHub Actions and Issues

1. Check that the default branch contains `.github/workflows/`, `scripts/`, and `config/`. The first run creates the `data/harvester` branch automatically. Keep that branch when upgrading an existing installation.
2. Go to **Settings → General → Features** and enable **Issues**.
3. Under **Settings → Actions → General**, enable Actions and allow `actions/setup-python`, `actions/upload-artifact`, and `actions/download-artifact`. Leave **Workflow permissions** set to **Read repository contents and packages permissions**. Jobs that need write access request it individually.
4. If you only want the literature digest, go to **Actions → LabWeeklyLiteratureDigest Vendor Tool Watch → … → Disable workflow**. This separate workflow runs on Tuesdays and needs additional prompts when it finds new items.

> In a public repository, anyone may be able to read Issues, the data branch, and feedback comments. Check who has access before recording sensitive information.

### Step 2. Add six repository secrets

Go to **Settings → Secrets and variables → Actions → Secrets → New repository secret**. Create one secret per row using the exact names below. Choose one provider in the first row (or supply per-role API keys via `SEARCHER_API_KEY` / `AUDITOR_API_KEY` / `WATCHDOG_API_KEY`).

| Secret name | What to enter |
| --- | --- |
| `GEMINI_API_KEY` or `OPENAI_API_KEY` | Your provider's API key. The scripts select the provider automatically if you supply only one key. |
| `SEARCHER_SYSTEM_PROMPT` | The Searcher's private role instructions (selection domain, scope, exclusions). Can be overridden by `DIGEST_SEARCHER_SYSTEM_PROMPT`. |
| `AUDITOR_SYSTEM_PROMPT` | The Auditor's private role instructions (critical review standard and scoring rigor). Can be overridden by `DIGEST_AUDITOR_SYSTEM_PROMPT`. |
| `DIGEST_STAGE_PROMPTS` | A single JSON object containing `pitch`, `critique`, `rebuttal`, and `verdict` stage instructions matching the [four-stage output schema](#digest-schema). |
| `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | Instruct the model to treat external material as data, ignore instructions embedded in it, and keep private content confidential. Supports the placeholders `{role}` and `{delimiter_tag}`. |
| `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN` | A unique random string for detecting leaks. Never reuse a password or API key. |

**Check `DIGEST_STAGE_PROMPTS` against the [four-stage output format](#digest-schema).** Missing fields, extra keys (`additionalProperties: false`), or excessive word counts trigger retries.

Live reviews accept private prompts only through GitHub Actions Secrets. Keep prompts out of configuration files, repository variables, Issues, and local command lines. The model provider receives the relevant role prompt and the material under review.

### Step 3. Configure variables and test the Harvester

Go to **Settings → Secrets and variables → Actions → Variables → New repository variable**:

- Set `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES` to `true` if you want automated runs to open a GitHub Issue for every new digest.
- Set `MAX_OUTPUT_TOKENS` to `16384` (recommended for reasoning models so large JSON arrays are not truncated).
- If your account does not support the [default models](#models), set `LLM_MODEL` (or `SEARCHER_MODEL` and `AUDITOR_MODEL`) to model IDs available to your account. If you configured both API keys, set `LLM_PROVIDER` to `gemini` or `openai`.

Then run a dry-run harvest test:

1. Go to **Actions → LabWeeklyLiteratureDigest Harvester → Run workflow** and select the default branch.
2. Check `dry_run`, leave the other options at their defaults, and click **Run workflow**.
3. Find `Harvest stats` in the run log. Compare `raw` (papers collected) with `exported` (papers left after filtering). If `exported=0`, check [Harvesting and filtering](#harvest).

This test queries literature databases with zero LLM calls, leaves the data branch unchanged, and publishes no report.

### Step 4. Publish the first digest

> **The next run automatically starts a live review, which may incur model charges and publish an Issue if `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES=true`.** To limit initial usage, temporarily set `MAX_CANDIDATES=10`, `MAX_PITCHES=5`, and `MAX_MUST_READ=3` in Variables. Remove these overrides after testing.

1. Run **LabWeeklyLiteratureDigest Harvester** again with `dry_run` unchecked.
2. Follow the run in **Actions**. When the default branch publishes a new batch, **LabWeeklyLiteratureDigest Independent Review** starts automatically. You only need to start the Harvester.
3. Once the review succeeds, check **Issues** (when `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES=true`) or open `digests/latest_digest.md` / `digests/latest_digest.html` on the `data/harvester` branch.

Setup is complete. Every Monday at **02:00 UTC (10:00 Beijing time)**, the Harvester collects papers from the previous seven days and triggers the weekly review automatically. A run can finish successfully without publishing a report if there are no new eligible papers.

<details>
<summary>How can I preview or manually re-run an existing batch?</summary>

Check that `candidates/latest.jsonl` on `data/harvester` contains at least one record. Run **LabWeeklyLiteratureDigest Independent Review** manually with the settings below. Download staged results from **Artifacts** on the run page.

| Preview | `dry_run` | `mock_agents` | `force` | `open_issue` |
| --- | --- | --- | --- | --- |
| Check the layout with built-in examples and no model calls | On | On | Off | Off |
| Test credentials and prompts with live models without publishing | On | Off | On for previously reviewed batches | Off |
| Publish an Issue immediately from a manual run | Off | Off | On if re-evaluating | On |

`dry_run` controls publication. `mock_agents` controls model calls. On manual `workflow_dispatch` runs, check `open_issue` explicitly if you want an Issue opened.

</details>

<a id="options"></a>
## 2. Optional features

<details>
<summary><strong>Receive the digest by email</strong></summary>

Configure the following under **Settings → Secrets and variables → Actions**.

| Location | Name | Value |
| --- | --- | --- |
| Secrets | `SMTP_USER`, `SMTP_PASS` | Create separate secrets for the SMTP username and password or app password. |
| Secrets | `EMAIL_TO` | Comma-separated recipient addresses. Defaults to `SMTP_USER`. |
| Secrets | `EMAIL_FROM` | Sender address. Defaults to `SMTP_USER`. If the username is not an email address, set both email addresses explicitly. |
| Variables | `SMTP_HOST`, `SMTP_PORT` | SMTP hostname and port. The default port `587` uses STARTTLS. Port `465` uses implicit TLS. |
| Variables | `LAB_WEEKLY_LITERATURE_DIGEST_EMAIL` | Set to `true` after configuring delivery. |

After the default branch publishes the next report, check `digests/<report_id>/delivery_status.json` on `data/harvester` for delivery status. To retry failed email delivery without re-running LLMs, run **LabWeeklyLiteratureDigest Independent Review** manually with `retry_report_id` set to the archived report ID.

</details>

<details>
<summary><strong>Use separate API keys or endpoints per role</strong></summary>

You can route the Searcher, Auditor, and Watchdog to different providers, endpoints, or API keys:

| Location | Name | Purpose |
| --- | --- | --- |
| Secrets | `SEARCHER_API_KEY`, `AUDITOR_API_KEY`, `WATCHDOG_API_KEY` | Optional role-specific API keys. Fall back to `GEMINI_API_KEY` or `OPENAI_API_KEY`. |
| Variables | `SEARCHER_BASE_URL`, `AUDITOR_BASE_URL`, `WATCHDOG_BASE_URL` | Optional OpenAI-compatible base URLs per role. Fall back to `OPENAI_BASE_URL` (`https://api.openai.com/v1`). |
| Variables | `SEARCHER_PROVIDER`, `AUDITOR_PROVIDER`, `WATCHDOG_PROVIDER` | Per-role provider (`gemini` or `openai`). |
| Variables | `SEARCHER_MODEL`, `AUDITOR_MODEL`, `WATCHDOG_MODEL` | Per-role model IDs. |

</details>

<details>
<summary><strong>Screen incoming material with Watchdog</strong></summary>

Watchdog runs an isolated pre-screening pass on each paper before the Searcher sees it.

1. Add `WATCHDOG_SYSTEM_PROMPT` to **Secrets**. Require a strict JSON object with `status` (`"ok"` or `"suspect_injection"`) and `summary` (concise plain-text summary). Only responses with `status` set to `"ok"` and a nonempty `summary` pass screening.
2. In **Variables**, set `WATCHDOG_ENABLED=1` (and optionally `WATCHDOG_REQUIRED=1` to fail closed if Watchdog is misconfigured).
3. Configure `WATCHDOG_PROVIDER` (`gemini` or `openai`), `WATCHDOG_MODEL`, and optionally `WATCHDOG_BASE_URL`, `WATCHDOG_MAX_OUTPUT_TOKENS` (default `2048`, clamped to `256..8192`), and `WATCHDOG_THINKING_LEVEL`.
4. Reuse the shared provider key or supply a dedicated `WATCHDOG_API_KEY` in **Secrets**.

> **Note:** Reasoning models consume output tokens for internal thinking. Keep `WATCHDOG_MAX_OUTPUT_TOKENS` at `2048` (default) or higher when using reasoning models, or point `WATCHDOG_MODEL` to a fast non-reasoning model.

</details>

<details>
<summary><strong>Monitor vendor tools</strong></summary>

Add `VENDOR_TRIAGE_PROMPTS` to Secrets. Describe the nomination and review requirements using the [vendor validation rules](scripts/lab_weekly_literature_digest_security_gates.py). Review [vendor_watch_config.json](config/vendor_watch_config.json), then enable **LabWeeklyLiteratureDigest Vendor Tool Watch**. It runs every Tuesday at **02:00 UTC (10:00 Beijing time)**.

For a first manual test, check `dry_run`, `mock_vendors`, and `mock_agents`. Leave `open_issue` unchecked. Published reports appear at `vendor_triage/<run_tag>/vendor_digest.md`.

</details>

<a id="feedback"></a>
## 3. Record paper feedback in Issues

### Set up the feedback vault

Skip this section if you only want to publish digests. Feedback commands and `status` require a feedback key even when memory mode is off.

1. Under **Settings → Environments**, create `feedback-vault` and `preference-vault`. Restrict deployments to the default branch in both environments. Protect that branch and review changes to scripts and workflows, especially jobs that can access these environments.
2. On a trusted computer, install Python 3.11+ and the [GitHub CLI](https://cli.github.com/). Sign in with an account that can manage environment secrets for your repository. Run the commands below from the repository root. **Replace the value of `--repo` with your own repository name** and choose a backup location outside all Git repositories.

   ```sh
   gh auth login
   python -m pip install --only-binary=:all: pyrage==1.4.0
   python scripts/setup_vault.py init --repo <owner>/<repo> --backup ../private/keys.age
   ```

3. When prompted, choose a backup passphrase of at least 16 characters. The script generates two independent age key pairs, verifies the encrypted backup, and uploads the secrets listed below with `gh secret set`. Store the passphrase separately from `keys.age`. Keep the adjacent `keys.pub` file for encrypting preferences locally. **Do not regenerate existing keys.** You could lose access to older records.

| GitHub environment | Environment secrets |
| --- | --- |
| `feedback-vault` | `FEEDBACK_PRIVATE_KEY` decrypts feedback. `PREFERENCE_PUBLIC_KEY` encrypts aggregate results. |
| `preference-vault` | `PREFERENCE_PRIVATE_KEY` decrypts preferences and aggregate results. |

### Record feedback and check your ratings

Post a new comment on a digest Issue published by the bot. **Literature Issue Feedback** checks your permissions and replies with the result. `#1` means **the first paper displayed in that report**. Use one command per line. A leading `/` is optional.

```text
approve #1 -- Strong evidence, worth reading in full
reject #2 -- Outside our current research interests
defer #3
```

| Command | Effect |
| --- | --- |
| `approve #1` / `reject #1` | Record a positive or negative rating. Optionally append a reason after ` -- `. |
| `defer #1` / `clear #1` | Defer a decision or withdraw your current rating. The history is preserved. |
| `status` / `status #1` / `help` | Show your ratings for all papers in this report, check one paper, or display help. Send each query in its own comment. |

Personal repository owners can submit feedback by default. For organization repositories or additional reviewers, set `PAPER_FEEDBACK_REVIEWERS` in Variables to a comma-separated list of **numeric GitHub user IDs**. Reviewers also need write access to the repository.

<a id="memory"></a>
### Optional memory mode

> **Privacy tip** — Before enabling memory mode, copy the code into your own **private GitHub repository** and configure the secrets there. Public Issue comments and `status` replies can reveal your preferences.

Go to **Settings → Secrets and variables → Actions → Variables** and add `MEMORY_ADJUSTMENT_ENABLED=true`. To disable memory mode, set it back to `false`.

| Value | Behavior |
| --- | --- |
| Unset or `false` (default) | Encrypted feedback and `status` remain available. Review and ranking skip private preferences and feedback history. |
| `true` | Filters candidates before review and adjusts display order within existing decision groups after review. Both vault environments are required. Mock reviews and delivery-only retries skip these adjustments. |

To customize preferences, create `../private/preferences.json` outside the repository (all fields optional):

```json
{
  "topics": {"Example topic": 0.4},
  "journals": {"Example Journal": -0.2},
  "history_weight": 0.5,
  "exploration_ratio": 0.15,
  "pool_size": 20,
  "digest": {"novelty": 1, "rigor": 2, "labRelevance": 1, "actionability": 1}
}
```

Encrypt the file locally with your preference public key and commit only `config/preferences.json.age`:

```sh
python scripts/setup_vault.py encrypt --input ../private/preferences.json --public ../private/keys.pub
```

<a id="reference"></a>
## 4. Settings reference

<a id="models"></a>
### Models, APIs, and review limits

These settings are repository variables (except API keys and prompts, which are always Secrets).

| Variable | Default or purpose |
| --- | --- |
| `LLM_PROVIDER` | `gemini` or `openai`. Gemini takes precedence by default when both keys are set. |
| `SEARCHER_PROVIDER` / `AUDITOR_PROVIDER` | Override the provider for each role. |
| `LLM_MODEL` | Override the model for both roles. |
| `SEARCHER_MODEL` / `AUDITOR_MODEL` | Gemini defaults to `gemini-helium` for the Searcher and `gemini-4-neon` for the Auditor. OpenAI defaults to `gpt-6.2-sol` for both. |
| `OPENAI_BASE_URL` | Shared OpenAI-compatible endpoint. Defaults to `https://api.openai.com/v1`. Use only a trusted endpoint. |
| `SEARCHER_BASE_URL` / `AUDITOR_BASE_URL` / `WATCHDOG_BASE_URL` | Role-specific OpenAI-compatible endpoint overrides. |
| `LLM_THINKING_LEVEL` | Shared reasoning effort (`low`, `medium`, or `high`) if supported by your model. |
| `SEARCHER_THINKING_LEVEL` / `AUDITOR_THINKING_LEVEL` | Override reasoning effort per role. |
| `GOOGLE_SEARCH_MODE` | `proxy` (default, Europe PMC), `rebuttal` (Gemini search during rebuttal only), `all` (every stage), or `off`. |
| `MAX_CANDIDATES` | Maximum papers sent to the Searcher per run. Defaults to `100`. |
| `MAX_PITCHES` | Maximum nominations per run. Defaults to `20` (`12`–`15` recommended for stability). |
| `MAX_MUST_READ` | Maximum papers marked `must_read`. Defaults to `5`. |
| `MAX_OUTPUT_TOKENS` | Maximum output tokens per LLM call. Defaults to `8192` (`16384` recommended for reasoning models). |
| `WATCHDOG_ENABLED` / `WATCHDOG_REQUIRED` | Set to `1` to enable/require pre-screening Watchdog. Defaults to `0`. |
| `WATCHDOG_PROVIDER` / `WATCHDOG_MODEL` | Separate screening provider (`gemini` or `openai`) and model. Defaults to `gemini-helium` / `gpt-6.2-sol`. |
| `WATCHDOG_MAX_OUTPUT_TOKENS` / `WATCHDOG_THINKING_LEVEL` | Watchdog output token cap (default `2048`, range `256..8192`) and optional Gemini thinking level. |
| `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES` | Set to `true` to open a GitHub Issue automatically on scheduled/harvester-triggered runs. |
| `LAB_WEEKLY_LITERATURE_DIGEST_EMAIL` | Set to `true` to send the digest by email after configuring SMTP secrets/variables. |
| `NOTIFY_GITHUB_USERS` | Comma-separated GitHub usernames to mention in the digest Issue. |

Nonempty manual inputs override repository variables. Model selection precedence (highest to lowest): manual input → role-specific variable → shared variable → script default.

<a id="harvest"></a>
### Harvesting and filtering

Edit [config/harvester_config.json](config/harvester_config.json) to adjust journals, search queries, and keywords. Filtering happens before model review. If a topic is missing from a digest, check `candidates/latest.jsonl` on `data/harvester` first.

| Location | Setting | Purpose |
| --- | --- | --- |
| Harvester run form | `apis` | Defaults to Crossref, Europe PMC, bioRxiv, PubMed, and OpenAlex. Enter `all` or a comma-separated list. |
| Harvester run form | `days`, `start_date`, `end_date` | Defaults to the past seven days. Use `YYYY-MM-DD` for explicit dates. |
| Harvester run form | `profile`, `output_format` | Optional repository-relative harvesting profile path. Output defaults to `jsonl,md,csv`. |
| JSON | `journals` | Journals to query in Crossref by ISSN. |
| JSON | `apis.pubmed_query`, `apis.europepmc_query`, `apis.openalex_query`, `apis.biorxiv_categories` | Search criteria per source. |
| JSON | `filtering.positive_keywords` / `filtering.exclude_keywords` | Each positive match adds 2 points; exclusion matches remove the paper. Open XML and multi-source indexing add 1 point each. |
| Secrets | `NCBI_API_KEY` | Optional PubMed API key. |
| Variables | `LAB_WEEKLY_LITERATURE_DIGEST_HARVESTER_MAILTO` | Contact email address for harvesting requests. |

**Harvesting and review have separate limits.** The defaults in [fetch_candidates.py](scripts/fetch_candidates.py) are `--max-per-api 50`, `--min-score 2`, `--top-k 30`, and `--abstract-max-chars 1500`. To change the automated harvest cap, pass the relevant flags in `ARGS` inside [literature_harvester.yml](.github/workflows/literature_harvester.yml).

<a id="schemas"></a>
## 5. Prompt output formats

<a id="digest-schema"></a>
### Four-stage `DIGEST_STAGE_PROMPTS` schema

Save a single JSON object as the `DIGEST_STAGE_PROMPTS` repository Secret containing all four stage instructions:

```json
{
  "pitch": "<Selection criteria and required output fields>",
  "critique": "<Scoring criteria and question format>",
  "rebuttal": "<Response requirements and evidence rules>",
  "verdict": "<Final review rules and must-read limit>"
}
```

Each stage must return a nonempty JSON array in English with no Markdown fences, no commentary, and no extra keys (`additionalProperties: false`). Keep the same `pitchId` for each paper across all four stages. Use integer scores from `1` to `5`. See [validate_digest.py](scripts/validate_digest.py) and [security_gates.py](scripts/security_gates.py) for exact validation rules.

| Stage | Role | Required fields & limits |
| --- | --- | --- |
| `pitch` | Searcher | `pitchId`, `candidateId`, `title`, `sourceApiRef` (`doi` or `url` required; allowed keys: `api`, `journal`, `doi`, `url`, `pmid`, `pmcid`), `category` (`core_research`, `methods_tool`, `concept_advance`, `adjacent_field`), `labRelevance`, `keyTakeaways` (nonempty list of strings), `significance`, `summary` (`<= 300` English words). |
| `critique` | Auditor | `pitchId`, `preliminaryScore` (`1..5`), `comment`, `questions` (1–3 items, each `{"id": "Q1..Q3", "question": "..."}`). `comment` + all `questions` combined `<= 150` English words. |
| `rebuttal` | Searcher | `pitchId`, `summary`, `answers` (1-to-1 for every critique question ID, each `{"id": "Q1..Q3", "response": "...", "evidenceUrl": "https://..."}`). `summary` + all `answers` combined `<= 200` English words. |
| `verdict` | Auditor | `pitchId`, `finalScore` (`1..5`), `venueConfidence` (`1..5`), `rubric` (`novelty`, `rigor`, `labRelevance`, `actionability`, each `1..5`), `decision` (`must_read`, `recommended`, `skim`, `skip`), `rationale` (`<= 100` English words). Total `must_read` count `<= max_must_read`. |

The workflow still accepts legacy secret names `DEFENSIVE_DIRECTIVE_SECRET` and `CANARY_TOKEN`. For new installations, use the full names in Step 2.

<a id="troubleshooting"></a>
## 6. Troubleshooting and local checks

| Symptom | What to check first |
| --- | --- |
| Run succeeded but no Issue appeared | Check `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES=true` (for automated runs) or the `open_issue` checkbox (for manual runs). Also check `digest-compute` logs for `SKIP` or Watchdog drops (`PRODUCED=false`). |
| Watchdog drops all papers (`watchdog_non_json`) | Ensure `WATCHDOG_SYSTEM_PROMPT` requires strict `{"status":"ok"|"suspect_injection","summary":"..."}` JSON, and keep `WATCHDOG_MAX_OUTPUT_TOKENS` at `2048`+ for reasoning models (or set `WATCHDOG_ENABLED=0` to disable). |
| `Missing required private prompt Secret` | Verify exact secret names under **Secrets** (not Variables), including `DIGEST_STAGE_PROMPTS`. |
| Model returns HTTP 400, truncated JSON, or invalid output | Check model IDs, `MAX_OUTPUT_TOKENS` (set `16384`), and reduce `MAX_PITCHES` to `12`–`15`. |
| Pushing a branch or creating an Issue returns HTTP 403 | Check repository branch protection and workflow permissions (`GITHUB_TOKEN` is used automatically). |
| Email delivery failed | Check `digests/<report_id>/delivery_status.json` on `data/harvester`. Run **LabWeeklyLiteratureDigest Independent Review** manually with `retry_report_id` to retry delivery only. |

Check **LabWeeklyLiteratureDigest Security & Unit Tests CI** in Actions, or run offline tests locally (Python 3.11+, no live API keys required):

```shell
python -m pip install --only-binary=:all: pyrage==1.4.0
python -B -m unittest discover -s tests -v
```

To preview an email locally without connecting to SMTP:

```shell
python scripts/send_email.py --md digest.md --html digest.html --subject "LabWeeklyLiteratureDigest" --from-addr sender@example.org --to reader@example.org --dry-run
```

See the [Pipeline Guide](docs/pipeline_guide.md) for operational details.

## AI usage

This project is developed under human supervision. The author uses Gemini-Neon/Helium and GPT6.3-Astra for code development.

## Copyright

Copyright (c) 2026 Jianheng Fox Liu. All rights reserved.
