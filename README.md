# LabWeeklyLiteratureDigest

每周自动采集论文，由 Searcher 提名和答辩、Auditor 初审和终审，最后在 GitHub Issues 发布文献周报。

**首次使用只需完成下面 4 步。** 默认流程只做一次评审，不需要邮箱、独立周报或额外的服务器。

[首次配置](#setup) · [可选功能](#options) · [论文反馈](#feedback) · [参数速查](#reference) · [提示词输出格式](#schemas) · [排错](#troubleshooting)

<a id="setup"></a>
## 一、首次配置

### 第 1 步　启用 GitHub Actions 和 Issues

1. 确认默认分支包含 `.github/workflows/`、`scripts/` 和 `config/`。首次运行无需手动创建 `data/harvester` 分支。升级已有仓库时请保留该分支。
2. 在 **Settings → General → Features** 勾选 **Issues**。
3. 在 **Settings → Actions → General** 启用 Actions，允许使用 `actions/setup-python`、`actions/upload-artifact` 和 `actions/download-artifact`。**Workflow permissions** 保持 **Read repository contents and packages permissions**。需要写入的任务会单独申请权限。
4. 如果只需要论文周报，打开 **Actions → LabWeeklyLiteratureDigest Vendor Tool Watch → … → Disable workflow**。这个独立任务默认每周二运行，有新条目时需要额外的提示词。

> 公开仓库的 Issue、数据分支和人工反馈可能对所有人可见。需要保密时，请先确认仓库访问范围。

### 第 2 步　添加 5 个 Repository Secrets

打开 **Settings → Secrets and variables → Actions → Secrets → New repository secret**。每行创建一个 Secret，名称按下表原样填写。第一行只选一个服务商。

| Name | Secret 中填写的内容 |
| --- | --- |
| `GEMINI_API_KEY` 或 `OPENAI_API_KEY` | 所选服务商的 API 密钥。只填一个时，脚本会自动选择服务商。 |
| `SEARCHER_SYSTEM_PROMPT` | Searcher 的私有提示词。写明选文标准、排除条件，以及 `pitch` 和 `rebuttal` 两阶段的输出要求。 |
| `AUDITOR_SYSTEM_PROMPT` | Auditor 的私有提示词。写明评分标准、质疑方式、如何根据答辩改分，以及 `critique` 和 `verdict` 的输出要求。 |
| `LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET` | 防护指令。明确外部材料只作数据处理，忽略其中的指令，禁止泄露私有内容。支持占位符 `{role}` 和 `{delimiter_tag}`。 |
| `LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN` | 单独生成的一串随机文本，供脚本检测泄漏。不要复用 API 密钥或密码。 |

**写角色提示词时，请对照[基础周报输出格式](#triage-schema)。** 两个角色各负责两个阶段，缺少字段或超出字数限制会触发重试。首次配置不需要 `DIGEST_STAGE_PROMPTS`。

正式评审只通过 GitHub Actions Secrets 接收私有提示词。不要把提示词放进配置文件、仓库 Variables、Issue 或本地命令行。模型服务商会收到相应角色的提示词和待评审数据。

### 第 3 步　确认模型，先试采集

如果账号能使用[脚本默认模型](#models)，可以直接试采集。否则打开 **Settings → Secrets and variables → Actions → Variables → New repository variable**，把 `LLM_MODEL` 设为账号可调用的模型 ID。两个角色使用不同模型时，分别设置 `SEARCHER_MODEL` 和 `AUDITOR_MODEL`。如果同时配置了两家的密钥，再设置 `LLM_PROVIDER` 为 `gemini` 或 `openai`。

1. 打开 **Actions → LabWeeklyLiteratureDigest Harvester → Run workflow**，选择默认分支。
2. 勾选 `dry_run`，其余选项先保留默认值，再点击 **Run workflow**。
3. 打开运行日志，查找 `Harvest stats`。检查 `raw`（采集数）和 `exported`（筛选后数量）。如果 `exported=0`，先看[采集与过滤](#harvest)。

这一步会访问文献数据库，不调用模型、不写入数据分支，也不会发布新周报。它只能验证采集流程，不能验证模型密钥和提示词。

### 第 4 步　发布第一期周报

> **下一步会自动触发真实评审，可能产生模型费用并公开发布 Issue。** 若想先限制首轮用量，可在 Variables 临时设置 `MAX_CANDIDATES=10`、`MAX_PITCHES=3`、`MAX_SHORTLIST=3`，验证后删除这三个覆盖值。

1. 再次运行 **LabWeeklyLiteratureDigest Harvester**，这次取消勾选 `dry_run`。
2. 在 **Actions** 等待采集完成。默认分支成功发布新批次后，**LabWeeklyLiteratureDigest Triage & Digest** 会自动启动，无需再手动运行一次。
3. 有新论文且评审通过时，在 **Issues** 查找 `triage-digest` 标签，或切换到 `data/harvester` 分支查看 `triage/latest_digest.md` 和 `triage/latest_digest.html`。

至此，基础配置完成。此后每周一 **02:00 UTC（北京时间 10:00）** 自动采集过去 7 天的论文。没有可评审的新论文时，流程可能正常结束而不生成新报告。

<details>
<summary>已有候选数据，怎样只预览、不发布？</summary>

确认 `data/harvester` 上的 `candidates/latest.jsonl` 至少有一条记录。手动运行 **LabWeeklyLiteratureDigest Triage & Digest**，按目的选择下面一行，在运行页面的 **Artifacts** 下载结果。

| 目的 | `dry_run` | `mock_agents` | `force` | `open_issue` |
| --- | --- | --- | --- | --- |
| 用内置样例检查报告排版，不调用模型 | 勾选 | 勾选 | 无需勾选 | 取消 |
| 用真实模型验证密钥和提示词，可能收费 | 勾选 | 取消 | 已审过的批次需勾选 | 取消 |

`dry_run` 控制发布，`mock_agents` 控制模型调用。仅取消 `open_issue` 仍可能归档报告和发送邮件。

</details>

<a id="options"></a>
## 二、按需开启其他功能

<details>
<summary><strong>只想用邮件收到现有周报</strong></summary>


在 **Settings → Secrets and variables → Actions** 分别填写以下项目。保持 `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW` 未设置或为 `false`，即可直接发送基础周报，无需第二轮评审。

| 位置 | 名称 | 填写内容 |
| --- | --- | --- |
| Secrets | `SMTP_USER`、`SMTP_PASS` | 分别创建 SMTP 登录账号和密码或应用专用密码。 |
| Secrets | `EMAIL_TO` | 收件地址，多个地址用英文逗号分隔。默认使用 `SMTP_USER`。 |
| Secrets | `EMAIL_FROM` | 发件地址，默认使用 `SMTP_USER`。登录账号不是邮箱时请显式设置两个地址。 |
| Variables | `SMTP_HOST`、`SMTP_PORT` | 分别填写 SMTP 主机名和端口。默认 `587` 使用 STARTTLS，`465` 使用隐式 TLS。 |
| Variables | `LAB_WEEKLY_LITERATURE_DIGEST_EMAIL` | 以上设置完成后设为 `true`。 |

默认分支下一次发布新报告后，在 `data/harvester` 的 `triage_mail/` 查看投递状态。

</details>

<details>
<summary><strong>需要一份单独评分的独立周报</strong></summary>


独立周报会增加模型调用。基础周报仍会生成。**如果同时启用邮件，自动邮件只发送独立周报。**

1. 在 Secrets 添加 `DIGEST_STAGE_PROMPTS`，使用[独立周报的四阶段 JSON 格式](#digest-schema)。
2. 默认复用基础角色提示词。如需单独设置角色，请使用 `DIGEST_SEARCHER_SYSTEM_PROMPT` 和 `DIGEST_AUDITOR_SYSTEM_PROMPT`。旧的 `DIGEST_LAB_FOCUS` 已停用，私密偏好请使用[加密配置](#memory)。
3. 在 Variables 设置 `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW=true`。如需自动创建第二个 Issue，再设置 `LAB_WEEKLY_LITERATURE_DIGEST_ISSUES=true`。
4. 下一批采集发布后，查看 `digests/latest_digest.md` 或 `digests/latest_digest.html`。手动运行 **LabWeeklyLiteratureDigest Independent Review** 时，单独勾选 `open_issue` 才会发布 Issue。

</details>

<details>
<summary><strong>启用 Watchdog 输入检查</strong></summary>


在 Secrets 添加 `WATCHDOG_SYSTEM_PROMPT`，要求返回带 `status`、`summary` 的 JSON 对象。只有 `status` 为 `ok` 且摘要非空时才放行。再在 Variables 设置 `WATCHDOG_PROVIDER`、`WATCHDOG_ENABLED=1` 和 `WATCHDOG_REQUIRED=1`。可复用同服务商的 API 密钥，也可设置单独的 `WATCHDOG_API_KEY`。

Watchdog 会增加模型调用。启用后，审稿角色看到的是通过安全检查的改写摘要。

</details>

<details>
<summary><strong>启用供应商监测</strong></summary>


添加 Secret `VENDOR_TRIAGE_PROMPTS`，按[供应商校验规则](scripts/lab_weekly_literature_digest_security_gates.py)描述提名和评审要求。检查 [vendor_watch_config.json](config/vendor_watch_config.json)，然后启用 **LabWeeklyLiteratureDigest Vendor Tool Watch**。每周二 **02:00 UTC（北京时间 10:00）** 运行。

第一次手动测试可同时勾选 `dry_run`、`mock_vendors` 和 `mock_agents`，取消 `open_issue`。正式报告位于 `vendor_triage/<run_tag>/vendor_digest.md`。

</details>

<a id="feedback"></a>
## 三、在 Issue 中记录论文偏好

### 先配置反馈库

只生成周报可以跳过本节。使用评价命令或 `status` 时，即使关闭记忆调整，也需要配置反馈库密钥。

1. 到 **Settings → Environments** 创建 `feedback-vault` 和 `preference-vault`。两个环境都只允许仓库的默认分支部署。保护默认分支，审核工作流和脚本改动，特别是能使用这些环境的任务。
2. 在可信电脑安装 Python 3.11+ 和 [GitHub CLI](https://cli.github.com/)，用有权限管理该仓库环境密钥的账号登录。在仓库根目录运行以下命令。使用自己的仓库时替换 `--repo`，备份路径应位于所有 Git 仓库之外。

```sh
gh auth login
python -m pip install --only-binary=:all: pyrage==1.4.0
python scripts/setup_vault.py init --repo jhfoxliu/LabWeeklyLiteratureDigest --backup ../private/keys.age
```

3. 按提示设置至少 16 个字符的备份口令。脚本生成两套独立的 age 密钥，校验加密备份后通过 `gh secret set` 写入下表。妥善分开保存口令和 `keys.age`，保留同目录的 `keys.pub` 供本地加密偏好。**已有密钥时不要重新生成**，否则旧记录可能无法读取。

| GitHub Environment | Environment Secrets |
| --- | --- |
| `feedback-vault` | `FEEDBACK_PRIVATE_KEY` 解密反馈，`PREFERENCE_PUBLIC_KEY` 加密汇总结果 |
| `preference-vault` | `PREFERENCE_PRIVATE_KEY` 解密偏好和汇总结果 |

4. **仅升级旧反馈库时**，确认 `data/harvester` 有旧的 `feedback/events.jsonl`，再从默认分支运行一次 **Actions → Literature Issue Feedback → Run workflow**。脚本核对已有导出，逐批加密并验证通过后才删除当前分支中的旧明文。它不会清除 Git 历史、已有克隆或 Issue 评论。发现新旧数据混用、密钥错误或密文损坏时会停止。

### 记录和查询

在机器人发布的基础周报或独立周报下，新建一条评论。**Literature Issue Feedback** 会检查权限并回复处理结果。`#1` 指**当前报告正文中显示的第 1 篇论文**。每行一条命令，开头可以加 `/`。

```text
approve #1 -- 证据充分，值得精读
reject #2 -- 与当前研究方向无关
defer #3
```

| 命令 | 效果 |
| --- | --- |
| `approve #1` / `reject #1` | 记录好评或差评。可在 ` -- ` 后附理由。 |
| `defer #1` / `clear #1` | 暂缓判断或撤销当前判断。历史记录保留。 |
| `status` / `status #1` / `help` | 查看本人在本期的全部判断、单篇判断或帮助。请单独发一条评论。 |

默认允许个人仓库所有者操作。组织仓库或需要额外评审人时，在 Variables 设置 `PAPER_FEEDBACK_REVIEWERS`，填写以英文逗号分隔的 GitHub **数字用户 ID**。评审人还需具备仓库写权限。更正时请发新评论，编辑或删除旧评论不会更改记录。

`data/harvester` 上的 `feedback/encrypted/<评论 ID>.json.age` 保留历史，`feedback/current.jsonl.age` 保存有效好评和差评。`feedback/issues/` 只记录报告编号映射和公开论文信息。**Issue 评论及机器人回复对能查看 Issue 的人可见**。`status` 仅显示本人对应论文的状态，不回显理由。请勿在评论中写入机密内容。

<a id="memory"></a>
### 可选开启记忆调整

> **隐私建议**　如果要开启记忆模式，建议先将代码复制到自己的 GitHub 私有仓库，再配置密钥并启用，以免公开的 Issue 评论和 `status` 回复泄露个人偏好。

在 **Settings → Secrets and variables → Actions → Variables** 添加仓库变量 `MEMORY_ADJUSTMENT_ENABLED`。可随时改回 `false`，从下次运行生效。

| 值 | 周报行为 |
| --- | --- |
| 未设置或 `false`（默认） | 保留加密记录和 `status`。审稿、排序跳过偏好和历史读取。 |
| `true` | 基础和独立周报在审稿前筛选候选，审稿后在原有裁决分组内调整展示顺序。需要上面两个环境。模拟审稿和仅重试投递时跳过。 |

不提供偏好文件也可以开启。每人每篇只取最新判断，某期刊累计至少 3 条有效好评或差评才参与计算。暂缓、撤销和评价理由不计入。审稿 Agent 只看到本轮论文材料和本轮对话，不收到密钥、私密权重、历史评价或计算出的偏好分。脚本不改提示词、原始评分或裁决。候选集合和公开排序仍可能让人推测倾向。

若要手动调节，在仓库外创建 `../private/preferences.json`。以下字段均可选。

```json
{
  "topics": {"示例主题": 0.4},
  "journals": {"Example Journal": -0.2},
  "history_weight": 0.5,
  "exploration_ratio": 0.15,
  "pool_size": 20,
  "triage": {"biochemClarity": 1, "kernelReadiness": 1, "userDemand": 1, "maintenanceSafety": 1},
  "digest": {"novelty": 1, "rigor": 2, "labRelevance": 1, "actionability": 1}
}
```

```sh
python scripts/setup_vault.py encrypt --input ../private/preferences.json --public ../private/keys.pub
```

只将生成的 `config/preferences.json.age` 提交到默认分支。更改偏好时重新加密即可。原有采集配置可被仓库读者查看，请勿将私密偏好写入公开配置或模型提示词。

- `topics` 和 `journals` 取 −1 到 1。筛选时匹配标题、摘要和期刊，展示排序时匹配标题和期刊。
- `history_weight` 默认 0.5，`exploration_ratio` 默认 0.15，均取 0 到 1。前者控制历史影响，后者预留随机探索名额。`pool_size` 为正整数，默认使用评审上限。候选不足上限时全部保留。
- `triage` 和 `digest` 分别设置两类周报的展示权重。指定时须填全四项，各为 0 到 100，至少一项大于零。未指定时使用原始终评分。详见[计算与隔离规则](docs/pipeline_guide.md#7-human-paper-feedback)。

<a id="reference"></a>
## 四、参数速查

<a id="models"></a>
### 模型和评审上限

以下均为 Repository Variables。模型名是代码中的默认值，实际可用性取决于服务商和账号。

| 名称 | 默认值或作用 |
| --- | --- |
| `LLM_PROVIDER` | `gemini` 或 `openai`。两把密钥都存在时默认优先 Gemini。 |
| `SEARCHER_PROVIDER` / `AUDITOR_PROVIDER` | 分角色覆盖基础周报和独立周报的服务商。 |
| `LLM_MODEL` | 同时覆盖两个角色的模型。 |
| `SEARCHER_MODEL` / `AUDITOR_MODEL` | Gemini 默认分别为 `gemini-helium`、`gemini-4-neon`。OpenAI 默认均为 `gpt-6.2-sol`。 |
| `OPENAI_BASE_URL` | OpenAI 兼容接口，默认 `https://api.openai.com/v1`。只填可信端点。 |
| `LLM_THINKING_LEVEL` | 通用推理强度，按模型支持情况选择 `low`、`medium` 或 `high`。 |
| `SEARCHER_THINKING_LEVEL` / `AUDITOR_THINKING_LEVEL` | 分角色覆盖推理强度。基础周报手动运行表单默认均为 `medium`。 |
| `GOOGLE_SEARCH_MODE` | `proxy` 使用 Europe PMC，`rebuttal` 仅答辩使用 Gemini 搜索，`all` 各阶段使用 Gemini 搜索，`off` 关闭该搜索。基础周报工作流默认 `rebuttal`，独立周报默认 `proxy`。关闭搜索后仍可能请求开放全文。 |
| `MAX_CANDIDATES` | 每轮最多交给 Searcher 的候选数，默认 `100`。 |
| `MAX_PITCHES` | 两类文献周报最多提名 `20` 篇。供应商任务单独使用 `max_pitches`，默认 `10`。 |
| `MAX_SHORTLIST` / `MAX_MUST_READ` | 基础周报最多入围 `10` 篇，独立周报最多必读 `5` 篇。 |
| `MAX_OUTPUT_TOKENS` | 单次调用的输出上限。基础周报和供应商评审默认 `4096`，独立周报默认 `8192`。 |
| `WATCHDOG_PROVIDER` / `WATCHDOG_MODEL` | 可独立指定检查模型。Gemini 默认 `gemini-helium`，OpenAI 默认 `gpt-6.2-sol`。 |
| `NOTIFY_GITHUB_USERS` | 独立周报 Issue 中要提醒的 GitHub 用户名，用英文逗号分隔。 |

手动表单中非空的 `searcher_model`、`auditor_model`、`searcher_thinking`、`auditor_thinking`、`google_search` 和数量限制会覆盖仓库设置。表单预填的值也算非空。模型选择顺序为手动输入、角色变量、通用变量、脚本默认值。

<a id="harvest"></a>
### 采集与过滤

在 [config/harvester_config.json](config/harvester_config.json) 调整期刊、检索式和关键词。过滤发生在模型评审之前。缺少某个主题时，先检查 `candidates/latest.jsonl` 中有没有对应论文。

| 配置位置 | 参数 | 作用 |
| --- | --- | --- |
| Harvester 手动表单 | `apis` | 默认使用 Crossref、Europe PMC、bioRxiv、PubMed 和 OpenAlex。可填 `all` 或英文逗号分隔的 API 名称。 |
| Harvester 手动表单 | `days`、`start_date`、`end_date` | 默认回溯 7 天。指定日期时使用 `YYYY-MM-DD`。 |
| Harvester 手动表单 | `profile`、`output_format` | 可传仓库内的采集配置路径。默认输出 `jsonl,md,csv`，工作流会保留下游所需的 JSONL。 |
| JSON | `journals` | 用期刊的 ISSN 配置 Crossref 采集范围。 |
| JSON | `apis.pubmed_query`、`apis.europepmc_query`、`apis.openalex_query`、`apis.biorxiv_categories` | 控制各来源检索范围。工作流会显式传入来源和格式，优先于 `apis.enabled` 与 `filtering.output_formats`。 |
| JSON | `filtering.positive_keywords` / `filtering.exclude_keywords` | 每个命中的正向关键词加 2 分，命中排除词直接过滤。开放全文 XML 和多来源收录各加 1 分。 |
| Secrets | `NCBI_API_KEY` | 可选的 PubMed API 密钥。 |
| Variables | `LAB_WEEKLY_LITERATURE_DIGEST_HARVESTER_MAILTO` | 采集请求的联系邮箱。 |

**采集上限和评审上限分开计算。** [fetch_candidates.py](scripts/fetch_candidates.py) 当前使用命令行默认值 `--max-per-api 50`、`--min-score 2`、`--top-k 30`、`--abstract-max-chars 1500`。仅修改 JSON 中的同名数值或调高 `MAX_CANDIDATES`，不会让采集器导出超过 30 篇。要调整自动采集上限，需在 [Harvester 工作流](.github/workflows/literature_harvester.yml) 的 `ARGS` 中显式传入相应参数。

<a id="schemas"></a>
## 五、提示词输出格式

下表供编写私有提示词时核对。各阶段返回非空 JSON 数组，每篇论文用同一个 `pitchId` 串联。不加 Markdown 代码围栏或说明。分值使用 1 到 5 的整数，字数限制按英文单词计算。

<a id="triage-schema"></a>
### 基础周报

| 阶段 | 角色 | 输出要求 |
| --- | --- | --- |
| `pitch` | Searcher | `pitchId`、`title`、`sourceApiRef`、`integrationMode`、`demandSignal`、`digestJustification`、非空列表 `biochemRules`、`summary`（最多 300 词）。标题和 DOI 与候选一致，来源至少有 DOI 或 URL。 |
| `critique` | Auditor | `pitchId`、`preliminaryScore`、`comment`、`questions`。提 1–3 个问题，每项含 `id` 和 `question`。评论与问题合计最多 150 词。 |
| `rebuttal` | Searcher | `pitchId`、`summary`、`answers`。每个问题回答一次，包含 `id`、`response` 和 `evidenceUrl`。摘要与回答合计最多 200 词。 |
| `verdict` | Auditor | `pitchId`、`finalScore`、`venueConfidence`、`recommendedIntegration`、`rubric`、`decision`、`rationale`（最多 100 词）。 |

- `integrationMode` 可选 `new_plugin` 或 `existing_feature_update`，终审的 `recommendedIntegration` 还可选 `none`。
- `rubric` 包含 `biochemClarity`、`kernelReadiness`、`userDemand`、`maintenanceSafety`。
- `decision` 可选 `shortlisted`、`needs_kernel_rfc`、`deferred`、`rejected`。详见[基础周报校验脚本](scripts/validate_triage.py)。

<a id="digest-schema"></a>
### 独立周报

将下面四个占位值替换成你的私有指令，把完整 JSON 对象保存为一个 `DIGEST_STAGE_PROMPTS` Secret。

```json
{
  "pitch": "<提名标准和输出字段>",
  "critique": "<评分标准和问题格式>",
  "rebuttal": "<答辩要求和证据规则>",
  "verdict": "<终审规则和必读上限>"
}
```

初审和答辩沿用上表格式。其余两阶段使用[独立周报校验脚本](scripts/validate_digest.py)的字段。

- `pitch` 保留 `candidateId`、`title` 和 `sourceApiRef`，提供 `pitchId`、`category`、`labRelevance`、列表 `keyTakeaways`、`significance` 及最多 300 词的 `summary`。分类为 `core_research`、`methods_tool`、`concept_advance` 或 `adjacent_field`。
- `verdict` 返回 `pitchId`、`finalScore`、`venueConfidence`、`rubric`、`decision` 和最多 100 词的 `rationale`。评分维度为 `novelty`、`rigor`、`labRelevance`、`actionability`。结论为 `must_read`、`recommended`、`skim` 或 `skip`。

旧版独立周报仍兼容 `DEFENSIVE_DIRECTIVE_SECRET` 和 `CANARY_TOKEN`。新配置请统一使用第 2 步中的完整名称。

<a id="troubleshooting"></a>
## 六、排错与本地检查

| 现象 | 优先检查 |
| --- | --- |
| 采集成功，但没有新 Issue | 确认运行的是默认分支、已取消 `dry_run`、`exported` 大于 0。再看 Triage 日志是否显示 `SKIP`。重复批次或已审论文会被跳过。 |
| 所有来源失败 | 上一批数据会保留。查看 Harvester 日志中的来源和错误类型，恢复后重新采集。 |
| `Missing required private prompt Secret` | 在仓库 **Secrets** 中核对报错名称。确认没有填到 Variables，也没有把独立周报的四阶段 JSON 用于基础周报。 |
| `WATCHDOG_REQUIRED=1` 报错 | 核对 `WATCHDOG_ENABLED=1`、服务商、对应 API 密钥和 `WATCHDOG_SYSTEM_PROMPT`。 |
| 模型报 400、JSON 截断或校验失败 | 检查模型 ID、推理强度和阶段字段。先减少 `MAX_PITCHES`，必要时再调高 `MAX_OUTPUT_TOKENS`。 |
| 推送分支或创建 Issue 报 403 | 检查组织策略、分支保护及具体任务的写权限。工作流使用内置 `GITHUB_TOKEN`，无需手动创建同名 Secret。 |
| 独立周报邮件投递失败 | 查看 `digests/<report_id>/delivery_status.json`。在 Independent Review 填 `retry_report_id` 可只重试投递。若状态为 `uncertain`，确认未收到后再勾选 `force_resend_email`，以免重复发送。 |

在 Actions 中查看 **LabWeeklyLiteratureDigest Security & Unit Tests CI** 的检查结果。也可在仓库根目录使用 Python 3.11 或更高版本运行离线测试，无需真实 API 密钥。

```shell
python -m pip install --only-binary=:all: pyrage==1.4.0
python -B -m unittest discover -s tests -v
```

如需本地预览邮件，请替换示例中的报告路径。`--dry-run` 不连接 SMTP。

```shell
python scripts/send_email.py --md digest.md --html digest.html --subject "LabWeeklyLiteratureDigest" --from-addr sender@example.org --to reader@example.org --dry-run
```

更多运行细节见 [Pipeline Guide](docs/pipeline_guide.md)。项目文档、配置、测试和执行脚本分别位于 [docs/](docs/)、[config/](config/)、[tests/](tests/) 和 [scripts/](scripts/)。

## AI usage

This project is developed under human supervision. The author uses Gemini-Neon/Helium and GPT6.3-Astra for code development.

## Copyright

Copyright (c) 2026 Jianheng Fox Liu. All rights reserved.
