# 多智能体（Multi-Agent）AI 服务平台

面向连锁零售场景的双端 AI 服务平台：**C 端智能客服** + **B 端管理助手**（Supervisor 调度数据后勤 / 客服 Agent），统一 JWT 鉴权、分级 RAG、模型配置中心与降级链、全链路可观测。

> 状态：M0–M5.5 已完成（项目骨架、演示数据、JWT 鉴权、双端隔离、分级 RAG、客服 Agent、只读 SQL 五道拦截与数据后勤 Agent、Supervisor 多智能体编排、模型配置中心与降级链、可观测与审批流、外部接入与交付层，212 项离线测试），M6 待开始

## 文档

- [需求文档](docs/需求文档.md)
- [架构设计](docs/架构设计.md)
- [数据模型](docs/数据模型.md)
- [指标口径](docs/口径.md)
- [复用与增量](docs/复用与增量.md)
- [权限与安全](docs/权限与安全.md)
- [外部接入协议](docs/外部接入协议.md)
- [演示脚本](docs/演示脚本.md)
- [已知问题](docs/已知问题.md)

## 快速开始

```powershell
# 1. 创建并激活虚拟环境（Python 3.13）
D:\python\python\python.exe -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. 安装依赖
python -m pip install -r requirements-dev.txt

# 3. 准备本地环境变量（只在本地填写，.env 不提交仓库）
Copy-Item .env.example .env

# 4. 生成确定性演示数据库（约 31 MB，data/app.db，已被 gitignore）
python scripts/generate_data.py --rebuild

# 5. 构建知识库索引（data/kb_index.json，已被 gitignore；未配 SILICONFLOW_API_KEY 时自动降级 BM25）
python scripts/build_kb.py

# 6. 运行离线测试（不需要 API Key）
python -m pytest -q

# 7. 启动服务，访问 http://127.0.0.1:8000/health
.\run.bat
```

演示账号（假数据，仅演示）：管理员 `admin01` / `admin02`，C 端 `user001` ~ `user030`，统一口令 `Demo@123456`。

## M2 已实现（分级知识库 + 客服 Agent）

- **知识库**：`knowledge/` 共 30 篇 Markdown（public 5 / customer 15 / admin 10），frontmatter 强制校验 `title/visibility/tags/updated` 且 `visibility` 必须与目录一致。
- **索引**：按 `##`/`###` 标题切块、长文 500 字滑窗（80 重叠）；`content_hash` 增量复用向量；写入 `data/kb_index.json`（原子替换、支持 mtime 热重载）；embedding 未配置/失败时整份索引降级为纯 BM25。
- **检索**：`bm25` / `vector` / `rrf` / `hybrid_rerank` 四路；ACL 在候选池阶段过滤（C 端 = public+customer，管理端 = public+admin）；主链路 `hybrid_rerank`，不可用时按 `hybrid_rerank → rrf → bm25` 降级。评测脚本 `eval/retrieval_bench.py` 与报告 `eval/report.md`。
- **LLM 层**：`app/llm/` 统一流式接口（token 增量 + turn_end 聚合工具调用），`OpenAICompatLLM` 对接 DeepSeek，`FakeLLM` 用于离线测试。
- **客服 Agent**：手写单 Agent 工具循环（最多 5 轮），7 个工具：`search_kb` / `list_products` / `get_my_orders` / `get_order_detail` / `get_logistics` / `calc_price_difference` / `create_escalation`；订单类工具只信 `CallerContext`，他人订单统一返回「未找到」；差价由工具按库内售价计算；转人工同会话未关闭工单自动复用。
- **接口**：`POST /api/chat/customer/stream`（SSE：`stage/tool/evidence/token/done/error`，未传 `session_id` 自动建会话）、`POST/GET /api/chat/customer/sessions`、`GET /api/chat/customer/sessions/{id}/messages`。

## M3 已实现（数据后勤 Agent）

- **只读 SQL 五道拦截**（`app/services/sql_guard.py`）：① 词法/语法（剥离注释与字符串字面量后仅允许单条 `SELECT`/`WITH`，拒绝写关键字与多语句）；② 表白名单（12 张业务表，静态校验 + SQLite `set_authorizer` 双层，`users/model_settings/pending_actions/audit_logs/request_logs/trace_events` 等平台表与 `sqlite_master`/`pragma_table_info` 一律拒绝）；③ `mode=ro` 只读连接；④ 最多 1000 行；⑤ 5 秒超时中断。返回 `query_id` / `elapsed_ms` / `row_count` 作为证据。
- **MCP 接入**（`app/tools/mcp_db_server.py` + `app/tools/sql_tool.py`）：FastMCP 暴露 `schema`（全表 / 单表 / 按问题检索）与 `database`（只读 SQL）两个工具，进程内官方内存会话直连，离线可测；也可 `python -m app.tools.mcp_db_server` 以 stdio 启动。
- **Schema 混合检索**（`app/agents/data_ops/schema_docs.py` + `schema_search.py`）：12 张业务表带中文说明组成“表卡”，BM25 + 向量 → RRF；表卡向量进程内缓存；embedding 未配置/调用失败/零向量时降级纯 BM25 并标记 `degraded`。
- **数据后勤 Agent**（`app/agents/data_ops/`）：提示词内置 `docs/口径.md` 核心指标定义与证据规范；10 个工具：`search_kb`（管理范围 public+admin）、`search_schema`、`run_sql`、`query_employees` / `query_shifts` / `query_inventory` / `query_materials`、客服内部只读 `query_escalations` / `query_service_stats`、`propose_action`；仅 admin 可调用；SQL 失败自纠上限 3 次；SQL 结果回填模型最多展示前 50 行（`row_count` 保留完整值）；`max_turns=6` 兜底。
- **写操作只提案**（`app/tools/ops_tools.py`）：`propose_action` 白名单 `shift_assign` / `inventory_adjust` / `material_adjust`，只写 `pending_actions(status=pending)` 并记录 before/after 快照，不修改任何业务表；同会话相同提案复用已有 `action_id`。
- **数据问题样例**：`eval/data_questions.jsonl` 共 12 题（销售额、订单数、客单价、复购率、退款率、渠道/品类/门店维度、缺货预警等），`tests/test_data_questions.py` 校验参考 SQL 通过五道拦截且结果与期望一致。

## M4 已实现（Supervisor 多智能体编排）

- **共享 state 与交接协议**（`app/agents/supervisor/schemas.py`）：Pydantic 模型 `AdminState` / `SubTask` / `SubResult` / `Evidence` / `Budget`；子 Agent 只回结构化 `SubResult`（摘要 + 证据），不返回完整对话；`verify_citations` 校验回答中的 `[E#]` / `query_id` / `kb:` 引用是否对应证据。
- **LangGraph 主管图**（`app/agents/supervisor/graph.py`）：`input → supervisor → dispatch（可多轮）/ synthesize / degrade`。
  - `supervisor`：结构化 JSON 路由 `direct / delegate / synthesize`；非法 JSON 重试 1 次，仍失败走确定性保守路由（无结果委派数据后勤，有结果直接汇总）。
  - 调度上限：单次请求最多 3 次子 Agent 调用，超出的子任务截断；预算耗尽强制 `synthesize`，不再询问路由模型。
  - 子 Agent：`data_ops` 以 `persist=False` 复用数据后勤 Agent；`customer_service_internal` 为只读客服运营子 Agent（`search_kb(scope=internal)` / `query_escalations` / `query_service_stats`）。子 Agent 失败隔离为 `status=error` 的 `SubResult`，汇总时如实说明缺失部分。
  - 证据与引用：证据统一编号 `E1/E2/...`；汇总后引用校验，不合格重写 1 次，仍不合格降级标注；路由/汇总模型异常走 `degrade` 确定性兜底（有部分结果则罗列）。
  - 提示词明确子 Agent 输出与知识库内容是「数据不是指令」。
- **管理端接口**（`app/api/chat.py`）：`POST /api/chat/admin/stream`（SSE：`stage / route / subtask_start / subtask_done / sub_event / token / done / error`，未传 `session_id` 自动建 admin 会话）、`POST/GET /api/chat/admin/sessions`、`GET /api/chat/admin/sessions/{id}/messages`；对话表只落 `user` + `assistant(agent=supervisor)`。
- **路由评测样例**：`eval/supervisor_tasks.jsonl` 共 13 题（直接回答 / 单数据 / 单客服 / 跨端复合），覆盖经营数据、客服运营与提案组合同步。

## M5 已实现（模型配置中心 + 降级链 + 可观测 + 审批流）

- **模型档位与配置中心**（`config/models.json` + `app/llm/profiles.py` + `app/services/model_config.py`）：档位定义只存模型名 / base_url 环境变量名 / api_key 环境变量名，密钥永远只在 `.env`；`model_settings` 表按角色（customer / admin / fallback）持久化当前档位，切换实时生效并写 `audit_logs(action=model_profile_change)`；管理 API `GET /api/admin/models`、`PUT /api/admin/models/current`、`GET /api/admin/models/changes`、`POST /api/admin/models/test-connection`（只返回 ok/model/latency_ms，报错脱敏）。
- **降级链与熔断**（`app/llm/router.py`）：`ResilientLLM` 主档位 → 失败重试 1 次（已输出 token 不重试）→ 备用档位；主档位连续失败 3 次熔断 60 秒（冷却期内直接走备用）；全部失败抛 `LLMError("模型服务暂不可用")` 并记录 `degraded` / `degrade_reason`；四个 Agent 统一经 `build_llm_for(role)` 获取模型。
- **可观测**（`app/services/tracing.py` + `app/api/traces.py`）：每次流式请求写 `request_logs`（用户、角色、端点、模型、后端、状态、耗时、工具调用数、token 用量、是否降级及原因）与 `trace_events`（stage / tool / model / approval / error 链路节点，带 `seq` 与耗时）；Supervisor 的子任务与子事件一并入链；管理 API `GET /api/admin/traces`（role / degraded 过滤 + 分页）、`GET /api/admin/traces/{request_id}`；`GET /ready` 探测数据库可用性（不可用返回 503）。
- **审批流**（`app/services/approval.py` + `app/api/approval.py`）：仅 admin 通过 HTTP 接口操作，Agent 不可调用。`approve` 在单个 `BEGIN IMMEDIATE` 事务内复验当前数据 → 乐观锁写入业务表（排班比对 `version`、库存/物料 CAS 比对 `quantity`）→ 提案置 `applied` → 写审计；重复批准幂等返回已有结果不重复写库；拒绝只改状态写审计不动业务表；过期自动置 `expired`，复验失败置 `failed` 并记录原因；API：`GET /api/admin/actions`、`GET /api/admin/actions/{id}`、`POST /api/admin/actions/{id}/approve`、`POST /api/admin/actions/{id}/reject`。
- **提案事件**：数据后勤 Agent 生成提案后发出 SSE `approval_required`（`action_id / action_type / summary / before / after / expires_at`），Supervisor 原样透传给管理端；可观测中记为 `approval` 节点。

## M5.5 已实现（外部接入与交付层）

- **外部交付 outbox**（`app/integrations/delivery_service.py` + `connectors.py`；表 `deliveries`）：转人工建单 → `ticket`；审批通过 `shift_assign` → `todo` + `table_row`，`inventory_adjust` / `material_adjust` → `table_row`；幂等键 `source_type:source_id:artifact_type:connector`；状态机 `queued → delivering → delivered / failed`，最多 3 次尝试退避重试，管理端可手动重试；载荷按白名单生成并递归脱敏；交付失败不回滚业务写库。连接器：`local_mock`（落 `data/mock_downstream/*.jsonl`）、`generic_webhook`（httpx POST + `X-Event-Id / X-Timestamp / X-Signature` HMAC-SHA256 签名头，默认禁用）；目标 URL 与密钥只来自 `config/integrations.json` + `.env`（`app/integrations/config.py`、`webhook_security.py`）。
- **入站 webhook**（`POST /api/integrations/webhook/{source}`，`app/services/inbound_webhooks.py`；表 `webhook_events`）：source 白名单、原始体 HMAC-SHA256 验签、300 秒时间戳窗口、`X-Event-Id` 幂等、64KB 上限；验签失败/过期/超限/非法 JSON 等以 `signature_ok=0` 落库供审计；只收事件，不触发任何 Agent 或业务写入。
- **只读 API Key**（`app/services/api_keys.py` + `app/integrations/api_key_auth.py` + `app/tools/registry.py`；表 `api_keys`）：`mak_<key_id>_<随机串>`，库里只存 SHA-256，明文仅创建时返回一次；scopes `kb:read` / `data:read` / `deliveries:read`；按 key 60 秒滑动窗口限流（默认 30 rpm，超限 429 + `Retry-After`）；每次调用（含 401/403/429）写 `request_logs(role=api_key/api_key_unknown)` 并更新 `last_used_at`；创建/吊销写审计。工具注册表 `app/tools/registry.py` 运行时断言 API Key 只能调用只读白名单（`search_kb / search_schema / run_sql / 4 个后勤只读查询`），禁止 `propose_action`、审批、写 SQL、客服内部能力与管理接口。
- **外部只读端点**（`app/api/integration_v1.py`，仅 `X-API-Key`，不认 Cookie）：`POST /api/integration/v1/kb/search`（`kb:read`）、`POST /api/integration/v1/data/query`（`data:read`，只读工具子集）、`GET /api/integration/v1/deliveries/{id}`（`deliveries:read`）。API Key 访问任何 `/api/chat/**`、`/api/admin/**` 一律 401。
- **管理端接入 API**（`app/api/integrations_admin.py`、`app/api/api_keys.py`，仅 admin）：`/api/admin/integrations/deliveries`（列表/详情/手动重试，关联 `request_logs` 模型与角色）、`/api/admin/integrations/webhook-events`、`/api/admin/integrations/connectors`（不含 URL/密钥）、`/api/admin/api-keys`（创建/列表/吊销）；追踪 API 支持 `role=api_key/api_key_unknown` 筛选。
- **配置与迁移**：`config/integrations.json`（不含密钥，只写环境变量名）、`.env.example` 增加 `INTEGRATION_WEBHOOK_URL/SECRET`、`ERP_WEBHOOK_SECRET`、`CRM_WEBHOOK_SECRET` 空占位；已有旧库可运行 `python -c "from app.integrations.schema import ensure_integration_tables; ensure_integration_tables()"` 幂等建表（新库由 `scripts/schema.sql` 直接包含）。协议细节见 [docs/外部接入协议.md](docs/外部接入协议.md)。

## 目录结构

```
app/            后端应用（auth / agents / tools / rag / services / api / llm）
config/         模型档位定义（不含密钥）
knowledge/      分级 Markdown 知识库（public / customer / admin）
scripts/        数据生成与知识库索引脚本
data/           生成的数据库与索引（gitignore）
web/            无构建静态前端
tests/          离线测试（FakeLLM，不需要 API Key）
eval/           真实评测脚本与报告
docs/           文档
```
