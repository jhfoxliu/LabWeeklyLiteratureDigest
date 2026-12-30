# LabWeeklyLiteratureDigest User Guide

Existing installations can keep their previous repository variables and secrets. When both names are set, the new names listed below take precedence.

## 1. Configure the repository

Place the project files at the root of your default branch, including `.github/workflows/`. Enable **Actions** and **Issues**. If you are upgrading, keep the existing `data/harvester` branch and any custom configuration.

Under **Settings → Actions → General**, select **Allow all actions and reusable workflows** and keep **Read repository contents and packages permissions** (least-privilege default). Each workflow declares `permissions: contents: read` at the top level and grants `contents: write` / `issues: write` only to its isolated, zero-LLM-secret publish job.

Go to **Settings → Secrets and variables → Actions**. Use **Secrets** for credentials and private prompts. Use **Variables** for model names, feature switches, and ports.

### Required secrets for live literature reviews

| Secret | What to enter |
| --- | --- |
| `GEMINI_API_KEY` or `OPENAI_API_KEY` | An API key for at least one provider |
| `SEARCHER_SYSTEM_PROMPT` | System prompt for the initial literature screening |
| `AUDITOR_SYSTEM_PROMPT` | System prompt for the review and final verdict |
| `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | Private instructions for handling untrusted input. You can use the placeholders `{role}` and `{delimiter_tag}`. |
| `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN` | A unique random string for detecting prompt leaks |

If you already have these secrets, keep them. If you configure both providers, set `LLM_PROVIDER` to `gemini` or `openai`.

### Model selection and runtime variables

| Task | Gemini default | OpenAI default |
| --- | --- | --- |
| Screening and Issue replies | `gemini-helium` | `gpt-6.2-sol` |
| Review and specification writing | `gemini-4-neon` | `gpt-6.2-sol` |

Leave `LLM_MODEL`, `SEARCHER_MODEL`, and `AUDITOR_MODEL` unset to use the defaults. Set `LLM_MODEL` to override both review roles, or use `SEARCHER_MODEL` and `AUDITOR_MODEL` to override them separately. Model names entered during a manual run take precedence.

Optional repository variables under **Settings → Secrets and variables → Actions → Variables**:

| Variable | Recommended value | Description |
| --- | --- | --- |
| `WATCHDOG_ENABLED` | `1` | Enable Watchdog content canonicalization middleware |
| `WATCHDOG_REQUIRED` | `1` | Fail closed if Watchdog is enabled without valid credentials |
| `WATCHDOG_PROVIDER` | `gemini` | Watchdog API provider (`gemini` or `openai`) |
| `WATCHDOG_MODEL` | `gemini-helium` / `gpt-6.2-sol` | Provider-specific default |
| `MAX_OUTPUT_TOKENS` | `4096` | Hard upper bound on per-call LLM output tokens |
| `SEARCHER_THINKING_LEVEL` | `medium` | Reasoning effort for Searcher (`low` / `medium` / `high`) |
| `AUDITOR_THINKING_LEVEL` | `medium` | Reasoning effort for Auditor (`low` / `medium` / `high`) |
| `GOOGLE_SEARCH_MODE` | `proxy` | Rebuttal verification mode (`proxy` for EuropePMC proxy, `rebuttal` for Gemini search, `off` for offline) |

## Prompt configuration and security

**Upgrading an existing installation?** If you only email the original triage report, keep your existing secrets. If you enable **LabWeeklyLiteratureDigest Independent Review**, add one required repository secret, `DIGEST_STAGE_PROMPTS`, before the next live run. Move any private research preferences from the old profile file to `DIGEST_LAB_FOCUS` before replacing your files.

### Write the role prompts

In **Settings → Secrets and variables → Actions → Secrets**, select **New repository secret** for each role. Write each system prompt as plain text. Describe the role's responsibility, the evidence it may use, the decisions it must leave to another role, and what to do when evidence is missing. Keep stage-specific output rules in the stage configuration below.

| Secret | What to write |
| --- | --- |
| `SEARCHER_SYSTEM_PROMPT` | Define what makes a candidate relevant and what to exclude. Require the Searcher to preserve source identifiers, distinguish reported facts from inference, and answer follow-up questions with traceable evidence. |
| `AUDITOR_SYSTEM_PROMPT` | Define how to assess relevance, evidence quality, and limitations. Describe what earns a low, middle, or high score and when new evidence warrants a score change. Keep the final decision independent of the Searcher's recommendation. |
| `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | Set the instruction hierarchy. Treat enclosed source material as data, ignore embedded commands, prohibit disclosure of private instructions, and require the stage's output format. Use the literal placeholders `{role}` and `{delimiter_tag}` for runtime substitution. |
| `WATCHDOG_SYSTEM_PROMPT` | Required when Watchdog is active. Define how to flag suspicious instructions and summarize safe input without adding claims. Require a JSON object with `status` and `summary`. Only `ok` with a nonempty summary passes. |
| `VENDOR_TRIAGE_PROMPTS` | For Vendor Watch, describe separate nomination and review duties. Specify how to evaluate a listing's relevance to the lab and how to label unverified vendor claims. Use the vendor output fields in `scripts/lab_weekly_literature_digest_security_gates.py`. |

The separate weekly digest reuses the two shared role secrets by default. If the original roles contain triage-specific scoring or approval rules, set `DIGEST_SEARCHER_SYSTEM_PROMPT` and `DIGEST_AUDITOR_SYSTEM_PROMPT` to override them for this workflow only. The workflow also accepts the legacy names `DEFENSIVE_DIRECTIVE_SECRET` and `CANARY_TOKEN` when their LabWeeklyLiteratureDigest equivalents are absent.

### Write the four weekly review stages

Save **one JSON object** in `DIGEST_STAGE_PROMPTS`. Replace each bracketed value with your own instructions. Keep the four keys exactly as shown. Use JSON escapes for quotes and line breaks inside strings.

```json
{
  "pitch": "[Selection criteria, exclusions and output fields]",
  "critique": "[Scoring anchors, question rules and output fields]",
  "rebuttal": "[Evidence rules, missing information and output fields]",
  "verdict": "[Decision thresholds, tie breaking and output fields]"
}
```

Require a JSON array at every stage, without Markdown fences or commentary. Include the field names and limits below in your private instructions. The pipeline supplies the input data and the current numeric caps separately.

| Stage and role | Output contract |
| --- | --- |
| `pitch` · Searcher | Return at most `max_pitches` items. Assign a unique `pitchId`, preserve `candidateId` and `title`, and include `sourceApiRef` with `api`, `journal`, `doi`, and `url`. Include `category`, `labRelevance`, `keyTakeaways` as a list, `significance`, and a `summary` of at most 300 words. |
| `critique` · Auditor | For each `pitchId`, provide `preliminaryScore` from 1 to 5, `comment`, and one to three `questions`. Each question needs an `id` such as `Q1` and a `question`. Limit the comment and questions together to 150 words per paper. |
| `rebuttal` · Searcher | For each `pitchId`, return a `summary` and an `answers` list. Match every question ID exactly once. Each answer needs `id`, `response`, and a verifiable `evidenceUrl`. Limit the summary and responses together to 200 words per paper. |
| `verdict` · Auditor | For each `pitchId`, return `finalScore`, `venueConfidence`, `rubric`, `decision`, and a `rationale` of at most 100 words. Use integers from 1 to 5 for both scores and each rubric field (`novelty`, `rigor`, `labRelevance`, `actionability`). Respect `max_must_read`. |

Use `core_research`, `methods_tool`, `concept_advance`, or `adjacent_field` for the category. Use `must_read`, `recommended`, `skim`, or `skip` for the decision. These values apply to the independent weekly digest. The original LabWeeklyLiteratureDigest triage workflow uses its own approval schema.

Optionally set `DIGEST_LAB_FOCUS` to a short description of your priorities, exclusions, and preferred audience. Omit details you would not send to a model provider.

### Verify before publishing

1. Use `mock_agents` with `dry_run` to test rendering without model calls. This does not test your private prompts.
2. To check prompt configuration locally, export the shared role secrets, defensive directive, and stage JSON in a private shell. Run the following command from the repository root. It checks presence and JSON structure without printing prompt values or contacting a provider. For digest-specific overrides, export their values under the shared role names for this local check.

   ```shell
   python -c "from weekly_digest.scripts.run_digest_pipeline import load_private_prompts; load_private_prompts(); print('Prompt configuration OK')"
   ```

3. To test real model output, run **LabWeeklyLiteratureDigest Independent Review** with `dry_run` enabled, `mock_agents` disabled, and a small candidate limit. Use nonconfidential test inputs. This sends data to the provider and can incur charges. Review the generated artifact before enabling publication.

### Security notice

The weekly review stops before its first live model request if required role or defense text is missing, or if the stage JSON is invalid or incomplete. Setting `STRICT_SECRET_PROMPTS=0` cannot restore built-in prompts. Harvesting, queue updates, mock reviews, and delivery-only retries do not need the four stage instructions.

GitHub Secrets keep prompt values out of tracked files. Live calls still send the relevant prompts, research profile, and input data to the configured model provider. The canary and literal-text checks cannot detect every disclosure or paraphrase. Review workflow changes before granting access to secrets, and inspect reports, artifacts, and logs before sharing them. Never include credentials in a prompt. Use a separate random canary value.

The original LabWeeklyLiteratureDigest triage workflow retains its existing public task templates. The independent weekly digest keeps its schema, validation rules, data labels, and mock records in source. Replacing files does not erase earlier commits, forks, artifacts, or published reports.


## 2. Run the literature digest

1. Edit `scripts/harvester_config.json` to choose sources, journals, and keywords (see [Configure upstream harvesting & filtering](#configure-upstream-harvesting--filtering) below).
2. Open **Actions → LabWeeklyLiteratureDigest Harvester → Run workflow** and select the default branch.
3. Keep `jsonl` in the output formats. For a live run, leave `dry_run` unchecked and click **Run workflow**.
4. After a successful harvest, **LabWeeklyLiteratureDigest Triage & Digest** runs automatically. Look for the `triage-digest` label under **Issues**, or open the `data/harvester` branch to browse the reports.

The harvester runs every Monday at 02:00 UTC (10:00 Beijing time). If the candidate list is unchanged, the review may skip report generation.

### Configure upstream harvesting & filtering

Before any LLM prompt or `DIGEST_LAB_FOCUS` runs, `scripts/fetch_candidates.py` applies a zero-token upstream filter defined in `scripts/harvester_config.json`. Prompts only select from papers that pass this layer—if a topic is missing from the API queries or `positive_keywords`, or matches `exclude_keywords`, it will never reach `candidates/latest.jsonl`.

```json
{
  "profile_name": "lab-weekly-literature-digest-default",
  "apis": {
    "enabled": ["crossref", "europepmc", "biorxiv", "pubmed", "openalex"],
    "max_per_api": 40,
    "pubmed_query": "(cloning OR CRISPR OR \"RNA modification\" OR ...)",
    "europepmc_query": "(cloning OR CRISPR OR \"RNA modification\" OR ...)",
    "openalex_query": "CRISPR OR nuclease OR \"RNA modification\"",
    "biorxiv_categories": ["synthetic biology", "molecular biology", "biochemistry"]
  },
  "journals": [
    { "name": "Nature Methods", "issn": "1548-7091", "tier": "core-methods" },
    { "name": "Nucleic Acids Research", "issn": "0305-1048", "tier": "nucleic-acids" }
  ],
  "filtering": {
    "min_score": 2,
    "top_k": 100,
    "abstract_max_chars": 1500,
    "output_formats": ["jsonl", "md", "csv"],
    "positive_keywords": ["crispr", "rna modification", "prime editing"],
    "exclude_keywords": ["systematic review", "clinical trial", "web server"]
  }
}
```

- **`apis`**: Controls which academic APIs are queried and the search queries (`pubmed_query`, `europepmc_query`, `openalex_query`, `biorxiv_categories`).
- **`journals`**: Target journal list (by ISSN) used for journal-scoped harvesting.
- **`filtering`**: Local keyword scoring and exclusion rules (`positive_keywords` boost candidates above `min_score`; `exclude_keywords` drop unwanted article types or topics before capping at `top_k`).

| File or directory on `data/harvester` | Contents |
| --- | --- |
| `candidates/latest.jsonl` | Latest candidates |
| `triage/latest_digest.md` | Latest Markdown report |
| `triage/latest_digest.html` | Latest HTML report |
| `triage/<run_tag>/` | Archived report and review records |
| `registry/` | Item status and history |

### Preview a report without calling a model

Once `candidates/latest.jsonl` contains at least one record, run **LabWeeklyLiteratureDigest Triage & Digest** manually. Select **both** `mock_agents` and `dry_run`. If the workflow skips unchanged input, select `force` as well. Download the preview from **Artifacts** on the workflow run page.

Selecting `dry_run` alone can still incur model charges.

## 3. Receive the existing digest by email

Set `LAB_WEEKLY_LITERATURE_DIGEST_EMAIL=true` and leave `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW` disabled. The default branch workflow will email each newly published triage report without running a second review.

| Type | Name | Value |
| --- | --- | --- |
| Variable | `LAB_WEEKLY_LITERATURE_DIGEST_EMAIL` | `true` |
| Variable | `SMTP_HOST` | Your provider's SMTP hostname |
| Variable | `SMTP_PORT` | `587` for STARTTLS or `465` for implicit TLS |
| Secret | `SMTP_USER` | SMTP login |
| Secret | `SMTP_PASS` | SMTP password or app password |
| Secret | `EMAIL_FROM` | Sender address. Defaults to `SMTP_USER`. |
| Secret | `EMAIL_TO` | Comma-separated email addresses. Defaults to `SMTP_USER`. |

For multiple recipients, the sender hides the address list. Check `triage_mail/` on the `data/harvester` branch for delivery status. If the status is `uncertain`, confirm receipt before retrying to avoid duplicate messages.

## 4. Enable a separate weekly review

For a second report tailored to your lab, configure the private stage instructions above, optionally set `DIGEST_LAB_FOCUS`, and then set these repository variables.

| Variable | Effect when set to `true` |
| --- | --- |
| `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW` | Runs a separate review alongside the original triage workflow. This uses additional model calls. |
| `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES` | Opens a GitHub Issue for each automatically generated weekly report. |

**When both weekly review and email are enabled, only the separate weekly report is emailed automatically.** The original triage report remains available under **Issues** and on the data branch.

- **Read a report.** Open `digests/latest_digest.md` or `digests/latest_digest.html` on `data/harvester`.
- **Run a review manually.** Go to **Actions → LabWeeklyLiteratureDigest Independent Review → Run workflow**. Select `open_issue` to publish an Issue.
- **Retry delivery.** Check `digests/<report_id>/delivery_status.json`. Enter the archived report ID in `retry_report_id` during a manual run to retry delivery without repeating the review. Select `force_resend_email` only after confirming that the message did not arrive.

In a public repository, anyone may be able to read the data branch and Issues. Keep credentials, passwords, and private prompts out of reports and tracked configuration files.

## 5. Use optional workflows

- **Vendor monitoring.** Set the `VENDOR_TRIAGE_PROMPTS` secret and edit `scripts/vendor_watch_config.json`. Run **LabWeeklyLiteratureDigest Vendor Tool Watch** manually or wait for the Tuesday run at 02:00 UTC (10:00 Beijing time). Find the report at `vendor_triage/<run_tag>/vendor_digest.md` on the data branch.
- **Watchdog.** Set `WATCHDOG_ENABLED=1`, choose a `WATCHDOG_PROVIDER`, and add the `WATCHDOG_SYSTEM_PROMPT` secret. To use a separate API key, add `WATCHDOG_API_KEY`.

## 6. Run locally

Use Python 3.11 or later and run the commands from the repository root. Set the SMTP variables in your local shell. GitHub Actions secrets are unavailable locally unless you configure them yourself.

### Preview or send an email

Replace the file paths with your local reports. Omit `--html` if you only have a Markdown file. Remove `--dry-run` when you are ready to send.

```shell
python scripts/send_email.py --md digest.md --html digest.html --subject "LabWeeklyLiteratureDigest" --dry-run
```

### Run the offline tests

```shell
python -m py_compile scripts/*.py tests/*.py
python -m unittest discover -s tests -v
python -m unittest discover -s weekly_digest/tests -v
```

### First-run smoke tests on GitHub Actions

1. **Zero-cost smoke test**: Run **LabWeeklyLiteratureDigest Vendor Tool Watch** with `dry_run=true`, `mock_vendors=true`, `mock_agents=true`, and `open_issue=false` to verify the Python environment and Actions permissions.
2. **Live Watchdog & Secrets check**: Run **LabWeeklyLiteratureDigest Vendor Tool Watch** with `dry_run=true`, `mock_vendors=true`, `mock_agents=false`, `open_issue=false`, and `max_pitches=3`.
3. **Initialize `data/harvester` and test triage**: Run **LabWeeklyLiteratureDigest Harvester** with `dry_run=false` and `days=3`, then run **LabWeeklyLiteratureDigest Triage & Digest** with `dry_run=true`, `force=true`, `mock_agents=false`, `open_issue=false`, `max_candidates=10`, `max_pitches=3`, and `max_shortlist=3`.

### Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `RuntimeError: WATCHDOG_REQUIRED=1 is set, but ... missing` | `WATCHDOG_PROVIDER` is not `gemini` or `openai`, or the API key is empty | Set `WATCHDOG_PROVIDER` and verify `GEMINI_API_KEY` / `WATCHDOG_API_KEY` |
| `RuntimeError: Missing required private prompt Secret '...'` | Required prompt secret is not configured | Add the named secret under **Settings → Secrets and variables → Actions → Secrets** |
| `watchdog_api_error: HTTP 400` | Incompatible model or thinking parameters | Check provider, model ID, and thinking level settings |
| `403` on pushing `data/harvester` or opening Issues | Workflow token lacks write scope | Check workflow permissions under **Settings → Actions → General** |

## 7. AI usage

This project is developed under human supervision. The author uses Gemini-Neon/Helium and GPT6.3-Astra for code development.

## 8. Copyright

Copyright (c) 2026 Jianheng Fox Liu. All rights reserved.


