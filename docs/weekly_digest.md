# LabWeeklyLiteratureDigest 周报与邮件接口

本次集成基于 LabWeeklyDigest v13.1。保留 LabWeeklyLiteratureDigest 的采集入口、筛选规则、命令行参数、定时计划、原始数据格式和 GPLv3 许可。原有分诊、审计、供应商、注册表和 Issue 回复脚本独立运行。

## 先选运行方式

- **只给原版周报加邮件（推荐）**。设置 SMTP 参数和 `LAB_WEEKLY_LITERATURE_DIGEST_EMAIL=true`。保持 `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW` 关闭。原 LabWeeklyLiteratureDigest Triage & Digest 在默认分支正式发布后直接发送原报告，无需额外评审。相同 Markdown 内容只自动投递一次，状态保存在数据分支 `triage_mail/`。此步骤位于原发布步骤之后，发信失败不会撤回原报告。
- **额外启用独立周报**。设置 `LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW=true` 后，保留原 LabWeeklyLiteratureDigest 分诊和审批 Issue，另用 LabWeeklyDigest 评审，可能额外消耗模型额度。此时自动邮件只发送独立周报。手动正式运行独立周报时，打开邮件开关也会发送。
- **保持旧行为**。不设置任何开关。原分诊、注册表和审批 Issue 仍按原工作流运行。下文的 Issue 开关只作用于新增周报。

原报告如需重试，可从代码仓库运行 `python scripts/mail_triage.py --root <已检出的数据分支目录> --tag <原报告目录名>`。需要干净的 data/harvester 检出目录、写入权限和 SMTP 环境变量。该命令提交投递状态，跳过已成功的收件人。结果不确定时先核实收件情况，避免重复发送。

## 部署与开关

将项目目录里的文件合入代码分支，包含隐藏目录 `.github`，保留自己的配置和 `data/harvester` 分支。Python 3.11 及以上，无新增 pip 依赖。独立周报需要 DIGEST_STAGE_PROMPTS，研究偏好可通过 DIGEST_LAB_FOCUS 配置。详见 README。原采集继续使用 `scripts/harvester_config.json` 或原有 profile 参数。

在仓库 Settings → Secrets and variables → Actions 中按需配置。三个开关相互独立，均默认关闭。

| 类型 | 名称 | 用途 |
| --- | --- | --- |
| Variable | LAB_WEEKLY_LITERATURE_DIGEST_EXTRA_REVIEW | 设为 `true` 后，在原采集任务发布时入队，默认分支采集成功后自动运行周报 |
| Variable | LAB_WEEKLY_LITERATURE_DIGEST_EMAIL | 设为 `true` 后允许正式周报工作流发送 SMTP 邮件，包含手动正式运行 |
| Variable | LAB_WEEKLY_LITERATURE_DIGEST_ISSUES | 设为 `true` 后允许自动运行发布 Issue，手动运行使用 open_issue |
| Secret | GEMINI_API_KEY 或 OPENAI_API_KEY | 正式评审使用，沿用已有密钥，可通过 LLM_PROVIDER 选择 gemini 或 openai |
| Variable | OPENAI_BASE_URL、LLM_MODEL | 可选的兼容服务地址和模型名 |
| Variable | SMTP_HOST、SMTP_PORT | 邮件服务器和端口，587 使用 STARTTLS，465 使用隐式 TLS |
| Secret | SMTP_USER、SMTP_PASS | 登录名和 SMTP 授权密码 |
| Secret | EMAIL_FROM、EMAIL_TO | 发件地址和逗号分隔的纯邮箱地址，分别留空时回退到 SMTP_USER |

正式评审可能产生模型调用费用。公开仓库的数据分支和 Issue 可能公开周报内容。收件人使用密送，投递台账记录收件人标识。不要将密钥或收件名单提交到仓库。

## 独立周报的运行与重试

1. 已有非空 `candidates/latest.jsonl` 时，可手动执行 LabWeeklyLiteratureDigest Independent Review，勾选 mock_agents 和 dry_run。它使用模拟评审，不提交、不发信。单选 dry_run 仍可能调用模型。
2. 配置所需开关后，等待下一次 LabWeeklyLiteratureDigest Harvester，或手动运行一次正式采集。无需新建第二个采集任务。启用后不追溯重评历史候选，首轮无新文献且没有积压时可以不生成报告。
3. 采集只在开启周报时额外导出本轮候选和 DOI/PMID 关联。即使只选 MD 或 CSV，周报也能接收当批数据。周报模块在发布阶段入队并去重，保留 LabWeeklyLiteratureDigest 原始排名和截断逻辑。关闭自动周报不会删除历史队列。
4. 周报优先读 `digests/ogl_input.jsonl`，不存在时回退到 `candidates/latest.jsonl`。手动运行时请注意前者是最近一次开启周报时的快照。归档位于数据分支的 `digests/<report_id>/`，最新报告为 `digests/latest_digest.md` 和 `digests/latest_digest.html`。
5. 投递失败时在手动工作流填写 retry_report_id，可跳过评审重试原报告。仅在确认邮件未收到后再勾选 force_resend_email。已跳过的投递渠道不会因后来打开开关自动补发。手动重试 Issue 时需勾选 open_issue。
6. 回退时关闭三个开关并保留数据分支。已经运行的任务需要单独取消。若要撤销代码升级，回退代码提交即可。

## 独立邮件接口

三个开关只控制工作流。直接调用 Python 或命令行接口会按传入参数执行，默认真实发送。两种方式使用同一套 SMTP 配置，可用于其他 LabWeeklyLiteratureDigest 报告。无需启动 HTTP 服务。独立发送不会更新周报归档或自动去重跨次发送。

在仓库根目录测试命令行接口。将文件路径换成实际的报告路径。预览时需要配置发件人和收件人，无需真实密码。

```shell
python scripts/send_email.py --md digest.md --html digest.html --subject "LabWeeklyLiteratureDigest 周报" --dry-run
```

正式发送去掉 `--dry-run`。可选 `--result-json delivery.json` 保存脱敏投递结果。HTML 可省略。

```python
from scripts.send_email import send_report

code, result = send_report(
    subject="LabWeeklyLiteratureDigest 周报",
    markdown="# 本周概览",
    html="<h1>本周概览</h1>",
    recipients=["reader@example.org"],
    dry_run=True,
)
print(code, result["status"])
```

省略 recipients 时使用 EMAIL_TO 或 SMTP_USER。显式传空列表会触发 ValueError。Python 接口的配置错误也会触发 ValueError。返回码 0 表示预览完成或 SMTP 接受，1 表示可重试，2 表示命令行参数或配置错误，3 表示永久拒收，4 表示结果不确定。部分拒收时应先查看脱敏结果，避免重复投递给已接受的收件人。

## 离线回归

在根目录分两个进程运行，隔离原后端和周报模块中的同名脚本。

```shell
python -m unittest discover -s tests -v
python -m unittest discover -s weekly_digest/tests -v
```
