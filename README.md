# 多智能体（Multi-Agent）AI 服务平台

面向连锁零售场景的双端 AI 服务平台：**C 端智能客服** + **B 端管理助手**（Supervisor 调度数据后勤 / 客服 Agent），统一 JWT 鉴权、分级 RAG、模型配置中心与降级链、全链路可观测。

> 状态：M0–M1 已完成（项目骨架、演示数据、JWT 鉴权、双端隔离与 39 项离线测试），M2 进行中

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

# 5. 运行离线测试（不需要 API Key）
python -m pytest -q

# 6. 启动服务，访问 http://127.0.0.1:8000/health
.\run.bat
```

演示账号（假数据，仅演示）：管理员 `admin01` / `admin02`，C 端 `user001` ~ `user030`，统一口令 `Demo@123456`。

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
