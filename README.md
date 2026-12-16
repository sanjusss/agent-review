# agent-review

一个代理技能：让多个模型后端独立审核同一范围，再由一个汇总模型合并去重，生成 Markdown 报告。汇总只运行一次，失败时脚本列出各模型的审核结果路径，由调用方自行汇总。

`SKILL.md` 是技能定义，代理依据其中的规则调用执行入口 `agent-review.sh`（Bash + Python 3 标准库实现）。审核与汇总都通过各家的命令行程序完成；每次尝试分配独立的 `result/result.md` 供模型记录并修订自由正文，脚本不解析结构化结果。"完成"只表示进程正常退出且专属结果文件非空，不代表覆盖了全部范围。

## 安装

将整个目录放到代理的技能目录，目录名保持 `agent-review`（与 `SKILL.md` 的 `name` 一致）：

```bash
git clone <仓库地址> ~/.agents/skills/agent-review
# 或复制本目录到以下任一位置：
#   全局：~/.agents/skills/agent-review
#   项目：<项目>/.agents/skills/agent-review
```

然后创建本机模型配置：

```bash
cp models.conf.example models.conf
```

## 调用方式

在对话中使用准确英文名称 `agent-review`（或 `$agent-review`）明确要求调用，例如"使用 `agent-review` 审核最近一次提交"。中文名称、译名或"多模型审核"等描述不满足调用条件。

调用时可通过自然语言向代理说明以下选项，代理按 `SKILL.md` 的规则映射为脚本参数：

| 需求 | 对应参数 | 默认 |
|---|---|---|
| 指定审核模型（短名称，空格分隔） | `--review-models "a b"` | 全部启用审核的模型 |
| 指定汇总模型（须启用汇总） | `--summarizer-model 短名称` | `[summarizer]` 小节 |
| 每个模型的审核预算 | `--review-timeout`（`s`/`m`/`h`） | `2000s`，最多 2 次尝试 |
| 汇总时间上限 | `--summary-timeout` | `1200s`，只运行一次，失败不重试 |
| 指定报告路径 | 第二个位置参数 | 本次运行临时目录下的 `report.md` |
| 列出可用模型及角色 | `--list-models` | — |

## 依赖

- Bash、Python 3（只用标准库）
- 按 `models.conf` 中各模型 `backend` 的值安装对应命令行程序：

| backend | 命令行程序 | 说明 |
|---|---|---|
| `opencode`（默认） | `opencode` | `--standalone` 运行，仅放行当次结果目录的 `edit` 权限 |
| `codex` | `codex` | `codex exec`，项目只读，仅放行当次结果目录写权限 |
| `kimi` | `kimi` | 非交互模式，通过 `--add-dir` 放行当次结果目录 |
| `cursor` | `cursor-agent` | 非交互模式，通过 `--add-dir` 放行当次结果目录 |
| `agycli` | `agy` | `--mode accept-edits`，`--print-timeout` 跟随剩余预算；每次尝试结束（含超时、中断）后用 `agy conversations clean` 删除本次会话 |
| `devin` | `devin` | `-p` 非交互模式 |

## 配置

`models.conf` 每个小节定义一个模型，小节名即 `--review-models` 使用的短名称：

- `model`：模型 ID，原样传给后端 CLI 的 `--model` 参数。
- `backend`：上表中的后端名，省略时为 `opencode`。
- `effort`：思考强度（可选）。取值只能包含字母、数字、`.`、`_`、`-`，具体可选值由各命令行程序校验；传递方式见下表。
- `review_enabled`：是否参与审核（必填，只能是 `true` 或 `false`）。
- `summary_enabled`：是否可以担任汇总模型（必填，只能是 `true` 或 `false`）。
- `[summarizer]` 小节：默认汇总模型，填一个 `summary_enabled = true` 的短名称；省略时取第一个启用汇总的模型。

两个开关组合出四种角色：都为 `true` 时既审核也可汇总；只开 `review_enabled` 为仅审核；只开 `summary_enabled` 为仅汇总，不参与审核，也不计入审核状态；都为 `false` 为停用，条目仍按本节规则校验。`--list-models` 的 `roles` 列依次显示为 `review,summary`、`review`、`summary`、`disabled`。

省略 `--review-models` 时审核全部启用审核的模型；`--review-models` 中未启用审核的模型会被忽略并打印警告。`--summarizer-model` 和 `[summarizer]` 只能指定启用汇总的模型。以下情况脚本在启动模型前报错退出：开关缺失或取值不是 `true`/`false`、没有启用审核的模型、没有启用汇总的模型、汇总模型未启用汇总。

| backend | `effort` 传递方式 | 省略时 |
|---|---|---|
| `opencode` | `--model 模型ID#值`（opencode 变体名，取值随服务商而定） | 不传 |
| `codex` | `-c model_reasoning_effort="值"` | `high` |
| `cursor` | `--model '模型ID[effort=值]'`（仅参数化模型接受，其他模型运行时失败） | 不传 |
| `agycli` | `--effort 值` | 不传 |
| `kimi`、`devin` | 不支持，配置即报错 | — |

`models.conf` 为本机配置，已被 `.gitignore` 忽略；以 `models.conf.example` 为模板。

## 运行结果

每次运行创建独立临时目录 `${TMPDIR:-/tmp}/agent-review-*`，包含：

- `run.json`：运行状态、各模型每次尝试的退出码与正文字数，以及汇总的退出码、正文字数与失败原因。
- `run.log`：运行日志。
- `models/<编号>/answer.md`：各模型的审核正文；`attempt-N/` 下含当次专属结果 `result/result.md` 及原始 `stdout.log`、`stderr.log`。
- `summary/`：汇总的专属结果 `result/result.md`、原始日志与最终报告正文 `report-body.md`。

报告文件只含汇总正文，不含运行信息。退出码：

| 退出码 | 状态 | 含义 |
|---|---|---|
| `0` | `complete` | 所有模型正常退出且有正文，汇总成功 |
| `0` | `partial` | 至少一个模型完成，其余失败、超时或无正文；汇总成功 |
| `1` | `failed` | 没有模型完整完成 |
| `2` | `summary_failed` | 至少一个模型完成，汇总失败；脚本输出列出各模型 `answer.md` 路径，由调用方自行汇总 |
| `130` | `interrupted` | 运行被中断，已有结果保留 |

## 测试

```bash
cd /path/to/agent-review
python3 -m unittest tests.test_agent_review -v
```

所有模型命令由 `tests/mock_cli.py` 模拟，不需要真实后端和网络。
