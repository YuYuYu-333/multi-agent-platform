# 多智能体（Multi-Agent）AI 服务平台

面向连锁零售场景的双端 AI 服务平台：**C 端智能客服** + **B 端管理助手**（Supervisor 调度数据后勤 / 客服 Agent），统一 JWT 鉴权、分级 RAG、模型配置中心与降级链、全链路可观测。

> 状态：M0–M3 已完成（项目骨架、演示数据、JWT 鉴权、双端隔离、分级 RAG、客服 Agent、只读 SQL 五道拦截与数据后勤 Agent，140 项离线测试），M4 待开始

## 文档

- [需求文档](docs/需求文档.md)
- [架构设计](docs/架构设计.md)
- [数据模型](docs/数据模型.md)
- [指标口径](docs/口径.md)
- [复用与增量](docs/复用与增量.md)
- [权限与安全](docs/权限与安全.md)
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
