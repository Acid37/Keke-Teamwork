# Keke Teamwork

**让无状态 Agent 通过共享事实库协作的运行时。**

> 定位锚点：**派单是入口，记忆是通道，人只提要求。**

一次派单就是一次独立执行：没有聊天续轮，没有跨任务上下文继承。任务之间的连续性由**共享记忆层**承担——Agent 按需检索事实、执行后写回观测，不同角色按权限各司其职：写角色采证并修正事实库，只读角色独立核验并给出审查结论。前台只是一个提要求、收回执的壳。

人不在执行链路里做逐步确认，也不决定谁先谁后：提要求、等结果，只在可能带来破坏的决策上显式授权（高危命令默认拒绝并向模型说明原因与替代路径，`--yolo` 是显式放行）。「谁接谁的结论」这层编排目前是空的，不是系统的功能，也不是人的职责；日常形态就是一句话派一单，由 `main` 跑完。

> 本分支 `clean/cli-only` 由 2026-08 归档版清洗而来：已移除 Web UI、WebSocket 服务与 v0.4 工作流流水线。`main` 分支保留原始归档状态。

## 它是什么 / 不是什么

| 是 | 不是 |
|---|---|
| 一次性派单 + 回执的运维入口 | 聊天窗口 / 多轮续轮产品 |
| 单 Agent 主链路 + 可指定的角色 | 多 Agent 自动编排框架 |
| 按来源定信任、带证据重验的共享事实库 | 向量库 / 记忆草稿箱 |
| 本地 CLI + HTTPS 单页网关 | Web 应用 / 前端工程 |
| 工具与权限两道闸锁死角色边界 | 靠提示词自觉的分工 |
| 人只提要求、在破坏性决策上兜底 | 逐步人工确认 / 人肉编排 |

## 一分钟上手

```bash
# 1) 安装（Python 3.11+，OpenAI 兼容接口）
pip install -e .

# 2) 配置 ~/.keke-teamwork/config.json
#    {"provider":"openai","api_key":"<KEY>","base_url":"https://<端点>/v2","main_model":"<模型>"}

# 3) 本地发一单：stdout 只要最终答案，过程与产出清单走 stderr
keke -p "统计当前目录下的 Python 文件数量"

# 4) 远程发一单（口令登录走浏览器，程序调用用网关 token 文件里的 Bearer）
curl -s -X POST https://<网关域名>/tasks \
  -H "Authorization: Bearer $KEKE_TOKEN" -H "Content-Type: application/json" \
  -d '{"task":"核对 443 网关状态","agent":"auditor"}'
# → 202 {"id":"...","status":"queued","position":1}

# 5) 收回执
curl -s -H "Authorization: Bearer $KEKE_TOKEN" https://<网关域名>/tasks/<id>
```

交互式 `keke` 与 `keke list` 仍可用，但远程指挥的日常形态是「提要求 → 等回执」，不是守着窗口续轮。

## 三个部件

| 部件 | 位置 | 职责 |
|---|---|---|
| 核心 | 本仓库 `backend/` | 单 Agent 主链路、10 个工具、共享记忆、安全与产出账本 |
| 网关 | 工作区 `keke-remote/`，线上 `/opt/keke-remote` | HTTPS 串行派单网关 + 零依赖单页，**未纳入本仓库版本控制** |
| 状态 | `~/.keke-teamwork/` | 会话、角色定义、配置、追加式记忆 journal |

数据流：

```
浏览器 / 程序  ──POST /tasks──▶  网关（单 worker 串行）
                                  │  keke -p --session <run_id> --agent <角色>
                                  ▼
                        Agent 主链路（工具 + 系统提示词注入相关记忆）
                                  │  任务结束自动提炼文件产出
                                  ▼
                        ~/.keke-teamwork/memory/journal.jsonl
                                  ▲
                        其他任务、其他角色按需检索与重验
```

`run_id` 只用于隔离单次执行日志，不跨任务复用上下文；**任务之间的唯一信息通道是共享事实库**。

## 一次性派单与回执

`POST /tasks` 接受 `{"task": "...", "work_dir": "/abs/path"|null, "agent": "<agent_id>"|null}`，返回 `202 {"id","status":"queued","position"}`。回执落盘为 `tasks/<id>.json`：

| 字段 | 含义 |
|---|---|
| `id` / `run_id` | 任务 ID / 一次性执行日志 ID |
| `status` | `queued` → `running` → `succeeded` / `failed` / `timeout` / `interrupted` |
| `agent` | 实际执行角色，未指定时由 CLI 默认 `main` |
| `output` / `error` | 最终文本 / 错误摘要 |
| `files[]` | 产出清单，`{action, path}`，绝对路径，来自 `keke -p` 的 stderr |
| `exit_code` / 时间戳 | 退出码与 `created_at` / `started_at` / `finished_at` |

单 worker 串行（队列上限 20，单任务 900s 超时），默认**不放行 `--yolo`**；网关重启把遗留 `queued`/`running` 标为 `interrupted` 且不自动重跑。

## 共享记忆：核心协议

`~/.keke-teamwork/memory/journal.jsonl` 是追加式事件日志，既是记忆库也是审计：不静默覆盖、不直接删除，冲突由新观测把旧条目标为 `superseded` 并保留版本链。

**按来源定信任**

| 来源 | 信任 | 行为 |
|---|---|---|
| 工具 / 产出账本直接观测 | `observed` | 直接 `confirmed`，任务结束自动提炼文件产出 |
| 独立任务重复观测同一结论 | `derived` | 自动升为 `confirmed` |
| `memory_note` 写入 | `claimed` | `provisional`，可查可用但不冒充事实，不覆盖已确认条目 |

**状态与时效**：`confirmed` / `provisional` / `stale` / `superseded`。已确认事实超过 24 小时未复核即不再默认注入，避免旧观测冒充现状；系统提示词按当前任务检索未过期条目注入（默认最多 8 条、1500 字，带 UTC 时间戳）。

**证据重验**：`memory_reverify` 必须附实际核查证据，结论为 `confirmed`（刷新时效，可由独立来源把 `claimed` 升为 `derived`）、`stale`（待复核）或 `contradicted`（作废归档）。只有 `superseded` 是终态；`stale` 可凭证据恢复或作废。`memory_search(only_stale=true)` 可列出待重验条目。全部重验写入 journal 并保留证据。

**角色写入边界**：`agents.json` 的 `permissions` 中声明 ——

| 字段 | 作用 |
|---|---|
| `memory_write: none` | 只读角色，不能写记忆或重验 |
| `memory_write: claimed` | 仅可写 `provisional` 声称级记忆（显式声明权限时的默认） |
| `memory_write: observed` | 可用 `memory_reverify` 复核事实（`permissions` 为 `null` 的主 Agent 默认具备） |
| `memory_scopes: ["host:hk"]` | 限制可写入的 scope 前缀 |

条目的 `author` 与 `source` 绑定角色与任务，防止多 Agent 场景下猜测或自刷污染事实库。

## 角色与权限

`~/.keke-teamwork/agents.json` 定义角色；`keke -p "任务" --agent <id>` 或网关 `"agent"` 字段指定执行者。当前两个角色：

| 角色 | 工具 | 权限 | 定位 |
|---|---|---|---|
| `main` | 全部 10 个 | `permissions: null`（无额外限制，具备 `observed` 重验权） | 采证、写文件、写事实、按审查修正 |
| `auditor` | `read_file` / `grep_search` / `find_files` / `list_directory` / `memory_search` / `run_console` | `memory_write: none`、`max_command_risk: read_only` | 独立核验、指出差异与过期结论、不写任何东西 |

内置工具：`read_file`、`write_file`、`edit_file`、`run_console`、`grep_search`、`find_files`、`list_directory`、`memory_search`、`memory_note`、`memory_reverify`。

**命令风险策略**：不中断等待人工确认，按风险与角色预算直接放行或拒绝。

| 风险 | 默认行为 | `--yolo` |
|---|---|---|
| `read_only` | 放行 | 放行 |
| `normal` | 放行 | 放行 |
| `dangerous` | 拒绝（并向模型说明原因与替代路径） | 放行 |

`permissions.max_command_risk` 可收紧预算。`read_only` 白名单含常用只读命令，以及参数受限的观测命令（`ss`、`curl` 禁写盘/提交参数、仅特例放行 `-o /dev/null`、`openssl` 仅 `x509 -noout`）；任何 shell 串联、重定向、命令替换都会降级为 `normal`，避免只判首命令造成绕过。

起始目录（`-w` > `default_work_dir` > 当前目录）只是相对路径基准与项目上下文扫描起点，**不限制访问范围**；绝对路径与 `../` 均可自由访问。文件产出由惰性账本记录跨目录绝对路径清单（create / modify / delete）并支持回滚，仅 `~/.keke-teamwork/` 自保护。

## 远程网关

`keke-remote/server.py` 是一个零外部依赖的 `ThreadingHTTPServer` + 单 worker，`ui.py` 内嵌零依赖单页。线上由 systemd 托管于 `0.0.0.0:443`，Let's Encrypt 正式证书，`keke-cert-renew.timer` 每日检查续期。

| 接口 | 说明 |
|---|---|
| `GET /` | 单页界面（未登录显示登录框） |
| `POST /login` / `POST /logout` | 口令 → HttpOnly(+Secure) 会话 Cookie（7 天），失败 5 次锁 300s |
| `POST /tasks` | 派单，见上文 |
| `GET /tasks` | 最近 20 条回执 |
| `GET /tasks/{id}` | 单条完整回执 |
| `GET /health` | `{"ok":true,"queued":N}` |

鉴权两路：浏览器走口令 Cookie，程序走 `Authorization: Bearer <token>`；口令与 token 均为网关目录下 0600 文件，页面本身不含任何秘密。

前台是**回执流**：只提要求、收回执，不选会话；登录后恢复最近 8 条回执，抽屉只读 20 条存档。网关环境变量：`KEKE_REMOTE_HOST` / `KEKE_REMOTE_PORT` / `KEKE_REMOTE_TLS_CERT` / `KEKE_REMOTE_TLS_KEY` / `KEKE_REMOTE_KEKE` / `KEKE_REMOTE_TIMEOUT`。

## CLI 参考

```bash
keke "任务" [-w DIR] [--yolo] [--json]   # 常规 / 交互
keke -p "任务" [--session ID] [--agent ID] # headless：stdout 仅最终答案
keke list [--json]                        # 列出会话
keke --version
```

| 参数 | 作用 |
|---|---|
| `-w, --work-dir` | 起始目录（不限制访问范围） |
| `--yolo` | 放行高危命令（默认拒绝） |
| `-p, --print` | headless 模式；与 `--json` 互斥 |
| `--json` | stdout 输出 JSON Lines 事件流（初始化提示与日志走 stderr） |
| `--session ID` | 复用 / 新建指定 ID 会话，保持多轮上下文；复用时强制不继承 `--yolo` |
| `--agent ID` | 指定执行角色，默认 `main` |

主要事件：`agent.started`、`agent.text`、`agent.thinking`、`agent.completed`、`tool.call`、`files.changed`、`error`。`--json` 适合脚本消费完整事件流与结构化产出清单，`-p` 适合只要答案（`result=$(keke -p "任务")`），成功 0 / 失败非 0。

交互模式支持 `/workdir <路径>`、`/yolo`、`/list`、`/help`，`exit` 退出；也可 `python -m backend.cli ...`。

**环境变量覆盖**（或写入 `~/.keke-teamwork/config.json`）：`CT_PROVIDER` / `CT_API_KEY` / `CT_BASE_URL` / `CT_MODEL` / `CT_TITLE_MODEL` / `CT_CONSOLE_TIMEOUT` / `CT_WORK_DIR` / `default_work_dir`（JSON 项，支持 `~`）/ `KEKE_NO_COLOR` / `KEKE_VERBOSE`。模型按 Agent 定义解析（OpenAI 兼容含 DeepSeek，可选 Anthropic / Gemini）。

## 当前边界与取舍

- 任务之间**刻意没有机器可读的依赖或交接关系**：网关只收单、串行执行、落回执，不做编排；跨角色协作由外部按序派单驱动，属定位选择而非待修缺陷。代价是「下一单该发什么」目前仍需人自行判断。
- 角色定义与只读观测白名单是静态配置，新增角色或观测命令需改文件并同步两端。
- 事实库面向人的出口只有 `journal.jsonl` 与 Agent 侧检索工具，没有独立的状态视图。
- 网关代码、证书与 systemd 单元位于仓库之外，靠文件同步保持两端一致。

## 测试

```bash
pip install -e ".[test]"
pytest -q
```

全为确定性单元测试，不依赖真实 LLM/API 调用。当前双端各 390 个用例通过，Python 源码哈希一致。
