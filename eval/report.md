# 多智能体 AI 服务平台 · 评测报告

> 最近更新：2026-12-18（M2 检索选型对照实验）
> 原则：所有数字均来自实际运行，不预设、不编造；原始明细可通过末尾命令复现。

---

## 1. 检索选型对照实验（M2）

### 1.1 实验设置

| 项 | 值 |
|---|---|
| 目的 | 同一检索接口下对比 4 路候选，只把实测最优一路接入 Agent 主链路 |
| 语料 | `knowledge/` 30 篇 Markdown → 135 个 chunk（public 26 / customer 63 / admin 46） |
| 索引 | `data/kb_index.json`，构建时间 `2026-12-18T16:55:54`，embedding 模型 `BAAI/bge-m3`（1024 维，全量 135 块） |
| 重排模型 | `BAAI/bge-reranker-v2-m3` |
| 题库 | `eval/retrieval_questions.jsonl`，共 68 题：可回答 62 题（customer scope 34 题、admin scope 28 题）+ 无答案 6 题；每题标注 1~2 个精确相关 `chunk_id`；题目为口语化转述，不照抄文档原词 |
| 路线 | ① `vector`：bge-m3 余弦相似度；② `bm25`：中文二元组分词 + BM25(k1=1.5, b=0.75)，含疑问词停用表；③ `rrf`：向量 + BM25 各取前 20 做 RRF（k=60，按 `chunk_id` 去重）；④ `hybrid_rerank`：RRF 前 20 交给 bge-reranker 重排取前 5 |
| ACL | 四条路线均先按 scope 过滤候选池（customer → public+customer；admin → public+admin），再打分 |
| top_k | 5 |
| 运行时间 | 2026-12-18T21:21:49（本地直连 SiliconFlow，串行执行，含网络耗时） |

指标定义：

- **recall@5**：对每道可回答题，命中相关块数 / 标注相关块数，再对 62 题取平均（失败题按 0 计）
- **MRR@5**：首个相关块排名倒数（未命中记 0），对 62 题取平均
- **hit@1**：Top-1 即为相关块的题目占比
- **耗时**：进程内单次检索实际耗时（含内部计算与外部 API 调用），未做缓存预热
- **额外 API 调用/次**：除 LLM 外的检索外部调用数（embedding / rerank）

### 1.2 总体结果（2026-12-18，68 题）

| 路线 | recall@5 | MRR@5 | hit@1 | 无答案题 top1 均分 | 平均耗时(ms) | 额外 API 调用/次 | 失败数 | ACL 越权 |
|---|---|---|---|---|---|---|---|---|
| vector | 0.984 | 0.862 | 0.774 | 0.6144（余弦） | 342.2 | 1 | 0 | 0 |
| bm25 | 0.935 | 0.794 | 0.710 | 7.4162（BM25 原始分） | 0.2 | 0 | 0 | 0 |
| rrf | 0.968 | 0.884 | 0.823 | 0.0297（RRF 分） | 339.8 | 1 | 0 | 0 |
| **hybrid_rerank** | **1.000** | **0.903** | **0.823** | 0.1199（rerank 相关分） | 836.6 | 2 | 0 | 0 |

分 scope（可回答题）：

| 路线 | customer recall@5 (34 题) | customer MRR@5 | admin recall@5 (28 题) | admin MRR@5 |
|---|---|---|---|---|
| vector | 0.971 | 0.836 | 1.000 | 0.894 |
| bm25 | 0.912 | 0.787 | 0.964 | 0.804 |
| rrf | 0.971 | 0.837 | 0.964 | 0.940 |
| **hybrid_rerank** | **1.000** | **0.887** | **1.000** | **0.923** |

### 1.3 结论与主链路选型

**胜出路线：`hybrid_rerank`，接入主链路**（`app/rag/service.py` 的 `PRIMARY_ROUTE = "hybrid_rerank"`）。

- 唯一 recall@5 达到 1.000 的路线，MRR@5 最高（0.903），hit@1 与 rrf 并列第一（0.823）；两个 scope 的 recall 均为 1.000
- 代价：平均耗时 836.6ms（比 rrf 多约 0.5s）、每次查询 2 次外部调用（1 次 embedding + 1 次 rerank）
- 第一级降级 `rrf`：recall 0.968 / MRR 0.884 / 340ms，仅 1 次外部调用，降级损失很小
- 第二级降级 `bm25`：0.2ms、0 次外部调用，embedding/rerank 不可用时兜底
- 落选方案（vector / bm25 / rrf）保留在 `eval/retrieval_bench.py` 中作为对照脚本，不进主链路

### 1.4 误差分析与边界

1. **hybrid_rerank 有 11 题未把标注块排到第 1**，但不是答错：
   - 多例是知识库里同一事实有两处（FAQ 与详细文档），例如「会员积分怎么获取」（FAQ 积分条 vs 会员与积分规则）、「门店自提要等多久」（FAQ vs 自提服务说明）、「怎么申请电子发票」（FAQ vs 发票与购物凭证）、「支持哪些支付方式」（购物渠道说明 vs FAQ）——Top-1 内容正确，只是引用来源与标注块不同
   - 其余是语义相邻章节：客诉处理 vs 投诉升级路径、记录与复盘 vs 事件分级、数据与报表 vs 开店与闭店、可换货情形 vs 换货条件、门店分布 vs 公司概况、在线客服 vs 营业时间、价保细则 vs 无库存处理
   - 结论：题库标注以单一精确块为准偏严格；该结果也说明**引用校验需要允许同主题不同章节**，答出来源即可
2. **无答案题不能用统一分数阈值拒答**：四路分数尺度完全不同（余弦 0.54~0.68 并不低、BM25 原始分 2.6~14.3），向量余弦最高的无答案题 `u01 货到付款` 也达到 0.677。无答案识别后续放在 Agent 提示词与引用约束中处理，不设统一阈值
3. **ACL**：四路在 37 道 customer scope 题上 ACL 越权均为 0，customer 候选池从不包含 admin 块
4. **局限**：单次串行运行，未测并发与冷启动；延迟含网络波动；语料规模小（135 块），结论只对本知识库规模负责，chunk 规模大幅增长后需重测

### 1.5 复现命令

```powershell
.\.venv\Scripts\python.exe scripts\build_kb.py      # 构建索引（需 SILICONFLOW_API_KEY）
.\.venv\Scripts\python.exe eval\retrieval_bench.py  # 4 路对照，约 1~3 分钟
```

原始逐题明细：`data/reports/retrieval_bench.json`（本地生成，已 gitignore）。
