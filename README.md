# LabWeeklyLiteratureDigest

Publish a weekly literature digest in GitHub Issues. The Harvester collects recent papers. The Searcher nominates papers and answers questions from the Auditor, who reviews the evidence and issues a final verdict.

**Follow the four steps below to publish your first digest.** The default workflow runs one review. You can enable email delivery and an independent second review later. No separate server is required.

[Setup](#setup) · [Optional features](#options) · [Paper feedback](#feedback) · [Memory mode](#memory) · [Settings reference](#reference) · [Prompt output formats](#schemas) · [Troubleshooting](#troubleshooting)

<a id="setup"></a>
## 1. Set up your first digest

### Step 1. Enable GitHub Actions and Issues

1. Check that the default branch contains `.github/workflows/`, `scripts/`, and `config/`. The first run creates the `data/harvester` branch automatically. Keep that branch when upgrading an existing installation.
2. Go to **Settings → General → Features** and enable **Issues**.
3. Under **Settings → Actions → General**, enable Actions and allow `actions/setup-python`, `actions/upload-artifact`, and `actions/download-artifact`. Leave **Workflow permissions** set to **Read repository contents and packages permissions**. Jobs that need write access request it individually.
4. If you only want the literature digest, go to **Actions → LabWeeklyLiteratureDigest Vendor Tool Watch → … → Disable workflow**. This separate workflow runs on Tuesdays and needs additional prompts when it finds new items.

> In a public repository, anyone may be able to read Issues, the data branch, and feedback comments. Check who has access before recording sensitive information.

### Step 2. Add five repository secrets

Go to **Settings → Secrets and variables → Actions → Secrets → New repository secret**. Create one secret per row using the exact names below. Choose one provider in the first row.

| Secret name | What to enter |
| --- | --- |
| `GEMINI_API_KEY` or `OPENAI_API_KEY` | Your provider's API key. The scripts select the provider automatically if you supply only one key. |
| `SEARCHER_SYSTEM_PROMPT` | The Searcher's private instructions. Define selection criteria, exclusions, and the required outputs for `pitch` and `rebuttal`. |
| `AUDITOR_SYSTEM_PROMPT` | The Auditor's private instructions. Explain how to score papers, challenge claims, revise scores after the rebuttal, and format `critique` and `verdict`. |
| `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | Instruct the model to treat external material as data, ignore instructions embedded in it, and keep private content confidential. Supports the placeholders `{role}` and `{delimiter_tag}`. |
| `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN` | A unique random string for detecting leaks. Never reuse a password or API key. |

**Check both role prompts against the [standard digest output format](#triage-schema).** Each role handles two stages. Missing fields or excessive word counts trigger retries. You can leave `DIGEST_STAGE_PROMPTS` unset for the standard digest.

Live reviews accept private prompts only through GitHub Actions Secrets. Keep prompts out of configuration files, repository variables, Issues, and local command lines. The model provider receives the relevant role prompt and the material under review.

### Step 3. Choose a model and test the Harvester

If your account supports the [default models](#models), you can run the harvest test immediately. Otherwise, go to **Settings → Secrets and variables → Actions → Variables → New repository variable** and set `LLM_MODEL` to a model ID available to your account. To use different models for each role, set `SEARCHER_MODEL` and `AUDITOR_MODEL`. If you configured both API keys, set `LLM_PROVIDER` to `gemini` or `openai`.

1. Go to **Actions → LabWeeklyLiteratureDigest Harvester → Run workflow** and select the default branch.
2. Check `dry_run`, leave the other options at their defaults, and click **Run workflow**.
3. Find `Harvest stats` in the run log. Compare `raw` (papers collected) with `exported` (papers left after filtering). If `exported=0`, check [Harvesting and filtering](#harvest).

This test queries literature databases. It makes no model calls, leaves the data branch unchanged, and publishes no report. It verifies harvesting only. You will need a live review to test your model credentials and prompts.

### Step 4. Publish the first digest

> **The next run automatically starts a live review, which may incur model charges and publish a public Issue.** To limit initial usage, temporarily set `MAX_CANDIDATES=10`, `MAX_PITCHES=3`, and `MAX_SHORTLIST=3` in Variables. Remove these overrides after testing.

1. Run **LabWeeklyLiteratureDigest Harvester** again with `dry_run` unchecked.
2. Follow the run in **Actions**. When the default branch publishes a new batch, **LabWeeklyLiteratureDigest Triage & Digest** starts automatically. You only need to start the Harvester.
3. Once the review succeeds, look for the `triage-digest` label in **Issues**. You can also open `triage/latest_digest.md` or `triage/latest_digest.html` on the `data/harvester` branch.

Setup is complete. Every Monday at **02:00 UTC (10:00 Beijing time)**, the Harvester collects papers from the previous seven days. A run can finish successfully without publishing a report if there are no new eligible papers.

<details>
<summary>How can I preview an existing batch without publishing?</summary>

Check that `candidates/latest.jsonl` on `data/harvester` contains at least one record. Run **LabWeeklyLiteratureDigest Triage & Digest** manually with the settings below. Download the results from **Artifacts** on the run page.

| Preview | `dry_run` | `mock_agents` | `force` | `open_issue` |
| --- | --- | --- | --- | --- |
| Check the layout with built-in examples and no model calls | On | On | Off | Off |
| Test credentials and prompts with live models, which may incur charges | On | Off | On for previously reviewed batches | Off |

`dry_run` controls publication. `mock_agents` controls model calls. Turning off `open_issue` alone can still allow archiving and email delivery.

</details>

<a id="options"></a>
## 2. Optional features

<details>
<summary><strong>Receive the standard digest by email</strong></summary>

Configure the following under **Settings → Secrets and variables → Actions**. Leave `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW` unset or set it to `false` to email the standard digest directly.

| Location | Name | Value |
| --- | --- | --- |
| Secrets | `SMTP_USER`, `SMTP_PASS` | Create separate secrets for the SMTP username and password or app password. |
| Secrets | `EMAIL_TO` | Comma-separated recipient addresses. Defaults to `SMTP_USER`. |
| Secrets | `EMAIL_FROM` | Sender address. Defaults to `SMTP_USER`. If the username is not an email address, set both email addresses explicitly. |
| Variables | `SMTP_HOST`, `SMTP_PORT` | SMTP hostname and port. The default port `587` uses STARTTLS. Port `465` uses implicit TLS. |
| Variables | `LAB_WEEKLY_LITERATURE_DIGEST_EMAIL` | Set to `true` after configuring delivery. |

After the default branch publishes the next report, check `triage_mail/` on `data/harvester` for delivery status.

</details>

<details>
<summary><strong>Generate a second digest with independent scoring</strong></summary>

The independent review adds model calls. The standard digest still runs. **When both independent review and email are enabled, only the independent digest is emailed automatically.**

1. Add `DIGEST_STAGE_PROMPTS` to Secrets using the [four-stage JSON format](#digest-schema).
2. The independent review reuses the standard role prompts by default. To override them, set `DIGEST_SEARCHER_SYSTEM_PROMPT` and `DIGEST_AUDITOR_SYSTEM_PROMPT`. The workflow no longer uses `DIGEST_LAB_FOCUS`. Use [encrypted preferences](#memory) for private criteria.
3. Set `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW=true` in Variables. To publish a second Issue automatically, also set `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES=true`.
4. After the next harvest, check `digests/latest_digest.md` or `digests/latest_digest.html`. When you run **LabWeeklyLiteratureDigest Independent Review** manually, check `open_issue` to publish an Issue.

</details>

<details>
<summary><strong>Screen incoming material with Watchdog</strong></summary>

Add `WATCHDOG_SYSTEM_PROMPT` to Secrets. Require a JSON object with `status` and `summary`. Only responses with `status` set to `ok` and a nonempty summary pass screening.

Set `WATCHDOG_PROVIDER`, `WATCHDOG_ENABLED=1`, and `WATCHDOG_REQUIRED=1` in Variables. You can reuse the provider's API key or supply a separate `WATCHDOG_API_KEY` in Secrets.

Watchdog adds model calls. The reviewers receive rewritten summaries that have passed screening.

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
   python scripts/setup_vault.py init --repo jhfoxliu/LabWeeklyLiteratureDigest --backup ../private/keys.age
   ```

3. When prompted, choose a backup passphrase of at least 16 characters. The script generates two independent age key pairs, verifies the encrypted backup, and uploads the secrets listed below with `gh secret set`. Store the passphrase separately from `keys.age`. Keep the adjacent `keys.pub` file for encrypting preferences locally. **Do not regenerate existing keys.** You could lose access to older records.
4. **Only if you are migrating an older feedback vault**, confirm that `feedback/events.jsonl` exists on `data/harvester`. Run **Actions → Literature Issue Feedback → Run workflow** once from the default branch. The script checks the existing export, encrypts each batch, and verifies the results before deleting the plaintext files from the current branch. It stops if it finds mixed formats, an incorrect key, or damaged ciphertext. Previous Git commits, existing clones, and Issue comments remain unchanged.

| GitHub environment | Environment secrets |
| --- | --- |
| `feedback-vault` | `FEEDBACK_PRIVATE_KEY` decrypts feedback. `PREFERENCE_PUBLIC_KEY` encrypts aggregate results. |
| `preference-vault` | `PREFERENCE_PRIVATE_KEY` decrypts preferences and aggregate results. |

### Record feedback and check your ratings

Post a new comment on a standard or independent digest Issue published by the bot. **Literature Issue Feedback** checks your permissions and replies with the result. `#1` means **the first paper displayed in that report**. Use one command per line. A leading `/` is optional.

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

Personal repository owners can submit feedback by default. For organization repositories or additional reviewers, set `PAPER_FEEDBACK_REVIEWERS` in Variables to a comma-separated list of **numeric GitHub user IDs**. Reviewers also need write access to the repository. To correct a rating, post a new comment. Editing or deleting an earlier comment leaves the record unchanged.

On `data/harvester`, `feedback/encrypted/<comment_id>.json.age` stores the history and `feedback/current.jsonl.age` stores active positive and negative ratings. The `feedback/issues/` directory contains report numbering and public paper information.

**Anyone who can view the Issue can read comments and bot replies.** The `status` command shows your ratings without repeating your reasons. Keep confidential information out of comments.

<a id="memory"></a>
### Optional memory mode

> **Privacy tip** — Before enabling memory mode, copy the code into your own **private GitHub repository** and configure the secrets there. Public Issue comments and `status` replies can reveal your preferences.

Go to **Settings → Secrets and variables → Actions → Variables** and add the repository variable `MEMORY_ADJUSTMENT_ENABLED`. To disable memory mode, set it back to `false`. The change takes effect on the next run.

| Value | Behavior |
| --- | --- |
| Unset or `false` (default) | Encrypted feedback and `status` remain available. Review and ranking skip private preferences and feedback history. |
| `true` | Both digests filter candidates before review and adjust display order within existing decision groups after review. Both vault environments are required. Mock reviews and delivery-only retries skip these adjustments. |

Memory mode works without a preference file. Only the latest rating from each reviewer for each paper counts. A journal needs at least three active positive or negative ratings to influence selection or ranking. The calculation excludes deferred and withdrawn ratings and ignores written reasons.

The review agents receive the current papers and the discussion from the current run. They receive no vault keys, private weights, past ratings, or calculated preference scores. The scripts preserve the prompts, original scores, and verdicts. Readers may still infer preferences from the selected papers and their published order.

To customize preferences, create `../private/preferences.json` outside the repository. All fields are optional.

```json
{
  "topics": {"Example topic": 0.4},
  "journals": {"Example Journal": -0.2},
  "history_weight": 0.5,
  "exploration_ratio": 0.15,
  "pool_size": 20,
  "triage": {"biochemClarity": 1, "kernelReadiness": 1, "userDemand": 1, "maintenanceSafety": 1},
  "digest": {"novelty": 1, "rigor": 2, "labRelevance": 1, "actionability": 1}
}
```

Encrypt the file locally with your preference public key.

```sh
python scripts/setup_vault.py encrypt --input ../private/preferences.json --public ../private/keys.pub
```

Commit only the resulting `config/preferences.json.age` to the default branch. Re-encrypt the file whenever you change your preferences. Repository readers can see the Harvester configuration. Keep private preferences out of public configuration files and model prompts.

- `topics` and `journals` accept weights from −1 to 1. Candidate selection checks titles, abstracts, and journals. Display ranking checks titles and journals.
- `history_weight` defaults to 0.5 and controls the influence of past ratings. `exploration_ratio` defaults to 0.15 and reserves a share of the pool for random picks. Both accept values from 0 to 1.
- `pool_size` is a positive integer that defaults to the review limit. If fewer candidates qualify, the workflow keeps them all.
- `triage` and `digest` set display weights for the standard and independent digests. For each rubric you configure, supply all four weights from 0 to 100, with at least one above zero. If you omit a rubric, ranking uses the original final score. See [Calculation and isolation rules](docs/pipeline_guide.md#7-human-paper-feedback).

<a id="reference"></a>
## 4. Settings reference

<a id="models"></a>
### Models and review limits

These settings are repository variables. The model IDs below are the defaults in the code. Availability depends on your provider and account.

| Variable | Default or purpose |
| --- | --- |
| `LLM_PROVIDER` | `gemini` or `openai`. Gemini takes precedence by default when both keys are set. |
| `SEARCHER_PROVIDER` / `AUDITOR_PROVIDER` | Override the provider for each role in both digests. |
| `LLM_MODEL` | Override the model for both roles. |
| `SEARCHER_MODEL` / `AUDITOR_MODEL` | Gemini defaults to `gemini-helium` for the Searcher and `gemini-4-neon` for the Auditor. OpenAI defaults to `gpt-6.2-sol` for both. |
| `OPENAI_BASE_URL` | OpenAI-compatible endpoint. Defaults to `https://api.openai.com/v1`. Use only a trusted endpoint. |
| `LLM_THINKING_LEVEL` | Shared reasoning effort. Choose `low`, `medium`, or `high` if supported by your model. |
| `SEARCHER_THINKING_LEVEL` / `AUDITOR_THINKING_LEVEL` | Override reasoning effort per role. The standard digest's manual run form defaults both to `medium`. |
| `GOOGLE_SEARCH_MODE` | `proxy` uses Europe PMC. `rebuttal` enables Gemini search only during rebuttal. `all` enables it at every stage. `off` disables search, though the workflow may still retrieve open full text. The standard digest defaults to `rebuttal` and the independent digest to `proxy`. |
| `MAX_CANDIDATES` | Maximum papers sent to the Searcher per run. Defaults to `100`. |
| `MAX_PITCHES` | Both literature digests default to `20` nominations. The vendor workflow uses a separate `max_pitches` input that defaults to `10`. |
| `MAX_SHORTLIST` / `MAX_MUST_READ` | The standard digest defaults to `10` shortlisted papers. The independent digest defaults to `5` must-reads. |
| `MAX_OUTPUT_TOKENS` | Maximum output per call. Defaults to `4096` for standard and vendor reviews and `8192` for independent reviews. |
| `WATCHDOG_PROVIDER` / `WATCHDOG_MODEL` | Choose a separate screening model. Defaults to `gemini-helium` for Gemini and `gpt-6.2-sol` for OpenAI. |
| `NOTIFY_GITHUB_USERS` | Comma-separated GitHub usernames to mention in the independent digest Issue. |

Nonempty manual inputs override repository settings, including prefilled values for `searcher_model`, `auditor_model`, `searcher_thinking`, `auditor_thinking`, `google_search`, and numeric limits. Model selection follows this order of precedence from highest to lowest — manual input, role-specific variable, shared variable, script default.

<a id="harvest"></a>
### Harvesting and filtering

Edit [config/harvester_config.json](config/harvester_config.json) to adjust journals, search queries, and keywords. Filtering happens before model review. If a topic is missing from a digest, check `candidates/latest.jsonl` first to see whether the Harvester found relevant papers.

| Location | Setting | Purpose |
| --- | --- | --- |
| Harvester run form | `apis` | Defaults to Crossref, Europe PMC, bioRxiv, PubMed, and OpenAlex. Enter `all` or a comma-separated list of API names. |
| Harvester run form | `days`, `start_date`, `end_date` | Defaults to the past seven days. Use `YYYY-MM-DD` for explicit dates. |
| Harvester run form | `profile`, `output_format` | Supply a repository-relative path to a harvesting profile. Output defaults to `jsonl,md,csv`. The workflow keeps the JSONL required by downstream jobs. |
| JSON | `journals` | Define which journals to query in Crossref by ISSN. |
| JSON | `apis.pubmed_query`, `apis.europepmc_query`, `apis.openalex_query`, `apis.biorxiv_categories` | Set search criteria for each source. The workflow passes sources and formats explicitly, overriding `apis.enabled` and `filtering.output_formats`. |
| JSON | `filtering.positive_keywords` / `filtering.exclude_keywords` | Each positive keyword match adds 2 points. An exclusion match removes the paper. Open full-text XML and indexing by multiple sources each add 1 point. |
| Secrets | `NCBI_API_KEY` | Optional PubMed API key. |
| Variables | `LAB_WEEKLY_LITERATURE_DIGEST_HARVESTER_MAILTO` | Contact email address for harvesting requests. |

**Harvesting and review have separate limits.** The command-line defaults in [fetch_candidates.py](scripts/fetch_candidates.py) are `--max-per-api 50`, `--min-score 2`, `--top-k 30`, and `--abstract-max-chars 1500`. Changing the corresponding JSON values or raising `MAX_CANDIDATES` alone leaves the export limit at 30 papers. To change the automated harvest limit, pass the relevant flags in `ARGS` in the [Harvester workflow](.github/workflows/literature_harvester.yml).

<a id="schemas"></a>
## 5. Prompt output formats

Use these requirements when writing private prompts. Each stage must return a nonempty JSON array. Keep the same `pitchId` for each paper across all four stages. Omit Markdown fences and commentary. Use integer scores from 1 to 5. Word limits count English words.

<a id="triage-schema"></a>
### Standard digest

| Stage | Role | Required output |
| --- | --- | --- |
| `pitch` | Searcher | `pitchId`, `title`, `sourceApiRef`, `integrationMode`, `demandSignal`, `digestJustification`, a nonempty `biochemRules` list, and `summary` (up to 300 words). Match the candidate's title and DOI. Include a DOI or URL in the source reference. |
| `critique` | Auditor | `pitchId`, `preliminaryScore`, `comment`, and `questions`. Ask 1–3 questions, each with `id` and `question`. Limit the comment and questions to 150 words combined. |
| `rebuttal` | Searcher | `pitchId`, `summary`, and `answers`. Answer each question exactly once with `id`, `response`, and `evidenceUrl`. Limit the summary and answers to 200 words combined. |
| `verdict` | Auditor | `pitchId`, `finalScore`, `venueConfidence`, `recommendedIntegration`, `rubric`, `decision`, and `rationale` (up to 100 words). |

- `integrationMode` accepts `new_plugin` or `existing_feature_update`. The final `recommendedIntegration` field also accepts `none`.
- `rubric` contains `biochemClarity`, `kernelReadiness`, `userDemand`, and `maintenanceSafety`.
- `decision` accepts `shortlisted`, `needs_kernel_rfc`, `deferred`, or `rejected`. See the [standard digest validator](scripts/validate_triage.py).

<a id="digest-schema"></a>
### Independent digest

Replace all four placeholders with your private instructions. Save the entire JSON object as a single `DIGEST_STAGE_PROMPTS` secret.

```json
{
  "pitch": "<Selection criteria and required output fields>",
  "critique": "<Scoring criteria and question format>",
  "rebuttal": "<Response requirements and evidence rules>",
  "verdict": "<Final review rules and must-read limit>"
}
```

The critique and rebuttal stages follow the standard format above. The other stages use the fields defined in the [independent digest validator](scripts/validate_digest.py).

- `pitch` preserves `candidateId`, `title`, and `sourceApiRef`. Include `pitchId`, `category`, `labRelevance`, a `keyTakeaways` list, `significance`, and a `summary` of up to 300 words. Choose `core_research`, `methods_tool`, `concept_advance`, or `adjacent_field` for the category.
- `verdict` returns `pitchId`, `finalScore`, `venueConfidence`, `rubric`, `decision`, and a `rationale` of up to 100 words. Score `novelty`, `rigor`, `labRelevance`, and `actionability`. Choose `must_read`, `recommended`, `skim`, or `skip` for the decision.

The independent digest still accepts the legacy names `DEFENSIVE_DIRECTIVE_SECRET` and `CANARY_TOKEN`. For new installations, use the full names in Step 2.

<a id="troubleshooting"></a>
## 6. Troubleshooting and local checks

| Symptom | What to check first |
| --- | --- |
| The harvest succeeded but no Issue appeared | Check that you ran on the default branch with `dry_run` off and `exported` above zero. Look for `SKIP` in the Triage log. The workflow skips duplicate batches and previously reviewed papers. |
| All sources failed | The last batch stays available. Check the Harvester log for the affected sources and error types. Run the harvest again once the sources recover. |
| `Missing required private prompt Secret` | Look up the exact name in repository **Secrets**. Check for a value accidentally saved under Variables or an independent four-stage JSON prompt used for the standard digest. |
| `WATCHDOG_REQUIRED=1` causes an error | Check `WATCHDOG_ENABLED=1`, the provider, its API key, and `WATCHDOG_SYSTEM_PROMPT`. |
| The model returns HTTP 400, truncated JSON, or invalid output | Check the model ID, reasoning effort, and stage fields. Reduce `MAX_PITCHES` first. Raise `MAX_OUTPUT_TOKENS` if needed. |
| Pushing a branch or creating an Issue returns HTTP 403 | Check organization policies, branch protection, and the job's write permissions. The workflow uses the built-in `GITHUB_TOKEN`. You do not need to create it manually. |
| Independent digest email failed | Check `digests/<report_id>/delivery_status.json`. Set `retry_report_id` in Independent Review to retry delivery only. If the status is `uncertain`, confirm the recipient did not receive the message before checking `force_resend_email` to avoid duplicates. |

Check **LabWeeklyLiteratureDigest Security & Unit Tests CI** in Actions. You can also run the offline tests from the repository root with Python 3.11 or later. The tests require no live API keys.

```shell
python -m pip install --only-binary=:all: pyrage==1.4.0
python -B -m unittest discover -s tests -v
```

To preview an email locally, replace the sample report paths with your own. The `--dry-run` option skips the SMTP connection.

```shell
python scripts/send_email.py --md digest.md --html digest.html --subject "LabWeeklyLiteratureDigest" --from-addr sender@example.org --to reader@example.org --dry-run
```

See the [Pipeline Guide](docs/pipeline_guide.md) for operational details. The repository keeps documentation in [docs/](docs/), configuration in [config/](config/), tests in [tests/](tests/), and executable scripts in [scripts/](scripts/).

## AI usage

This project is developed under human supervision. The author uses Gemini-Neon/Helium and GPT6.3-Astra for code development.

## Copyright

Copyright (c) 2026 Jianheng Fox Liu. All rights reserved.
