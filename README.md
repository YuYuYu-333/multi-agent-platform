# 多智能体（Multi-Agent）AI 服务平台

面向连锁零售场景的双端 AI 服务平台：**C 端智能客服** + **B 端管理助手**（Supervisor 调度数据后勤 / 客服 Agent），统一 JWT 鉴权、分级 RAG、模型配置中心与降级链、全链路可观测。

> 状态：M0–M2 已完成（项目骨架、演示数据、JWT 鉴权、双端隔离、分级 RAG 与客服 Agent，71 项离线测试），M3 待开始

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
