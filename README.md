# 多智能体（Multi-Agent）AI 服务平台

面向连锁零售场景的双端 AI 服务平台：**C 端智能客服** + **B 端管理助手**（Supervisor 调度数据后勤 / 客服 Agent），统一 JWT 鉴权、分级 RAG、模型配置中心与降级链、全链路可观测。

> 状态：M0 开发中（骨架搭建阶段，功能尚未完成）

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

（M0 完成后补充：创建 `.venv` → 安装依赖 → 复制 `.env.example` 为 `.env` → 生成数据 → 启动）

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
