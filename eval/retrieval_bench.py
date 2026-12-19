"""
检索 4 路对照实验：同一索引、同一 ACL、同一套题，对比 recall@5 / MRR / 耗时 / 额外 API 调用。
用法: python eval/retrieval_bench.py
输出: 终端 Markdown 表格 + data/reports/retrieval_bench.json（逐题明细）
"""
from __future__ import annotations

import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rag.embeddings import SiliconFlowEmbedder
from app.rag.index import load_index
from app.rag.rerank import SiliconFlowReranker
from app.rag.retrievers import ROUTES, RouteUnavailable
from app.rag.service import configure, run_route_raw

QUESTIONS_PATH = ROOT / "eval" / "retrieval_questions.jsonl"
OUT_PATH = ROOT / "data" / "reports" / "retrieval_bench.json"
TOP_K = 5
# 每次查询的额外外部 API 调用：vector 1 次 embedding；rrf 1 次 embedding；hybrid_rerank 1 次 embedding + 1 次 rerank
EXTRA_API_CALLS = {"vector": 1, "bm25": 0, "rrf": 1, "hybrid_rerank": 2}


def load_questions() -> list[dict]:
    with QUESTIONS_PATH.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def run_all(questions: list[dict]) -> tuple[dict[str, list[dict]], object]:
    configure()  # 重新初始化服务状态，读取最新索引
    index = load_index()
    if not index.has_vectors:
        print("[警告] 当前索引没有向量，vector / rrf / hybrid_rerank 会失败")

    raw: dict[str, list[dict]] = {route: [] for route in ROUTES}

    for qi, q in enumerate(questions, start=1):
        for route in ROUTES:
            started = time.perf_counter()
            error = ""
            hits: list[dict] = []
            try:
                result = run_route_raw(q["question"], q["scope"], route, top_k=TOP_K)
                hits = [item.to_hit() for item in result.results]
            except RouteUnavailable as exc:
                error = str(exc)
            except Exception as exc:  # 实验脚本：记录异常继续跑，不中断整轮
                error = f"{type(exc).__name__}: {exc}"
            latency_ms = round((time.perf_counter() - started) * 1000, 1)

            ids = [h["chunk_id"] for h in hits]
            relevant = set(q["relevant"])
            first_rank = next((rank for rank, cid in enumerate(ids, start=1) if cid in relevant), None)
            raw[route].append({
                "id": q["id"],
                "scope": q["scope"],
                "answerable": q["answerable"],
                "hit_ids": ids,
                "first_rank": first_rank,
                "hit_relevant": len(set(ids) & relevant),
                "latency_ms": latency_ms,
                "error": error,
                "acl_violation": q["scope"] == "customer" and any(h["visibility"] == "admin" for h in hits),
                "top1_score": hits[0]["score"] if hits else None,
            })
        if qi % 10 == 0 or qi == len(questions):
            print(f"进度 {qi} / {len(questions)}")

    return raw, index


def summarize(
        questions: list[dict],
        raw: dict[str, list[dict]],
        index
) -> dict:
    answerable_ids = {q["id"] for q in questions if q["answerable"]}
    rel_counts = {q["id"]: len(q["relevant"]) for q in questions if q["answerable"]}

    summary: dict[str, dict] = {}
    for route in ROUTES:
        rows = raw[route]
        ok_rows = [r for r in rows if not r["error"]]
        # 失败题按 0 分计入分母，避免"只统计成功的题"造成虚高
        ans_rows = [r for r in rows if r["id"] in answerable_ids]
        n = len(ans_rows)
        recall = sum(r["hit_relevant"] / rel_counts[r["id"]] for r in ans_rows) / n if n else 0.0
        mrr = sum(1.0 / r["first_rank"] for r in ans_rows if r["first_rank"]) / n if n else 0.0
        hit1 = sum(1 for r in ans_rows if r["first_rank"] == 1) / n if n else 0.0

        unans = [r for r in ok_rows if r["id"] not in answerable_ids and r["top1_score"] is not None]
        lat = [r["latency_ms"] for r in ok_rows]
        errors = [r["error"] for r in rows if r["error"]]

        summary[route] = {
            "answered": len(ok_rows),
            "errors": len(errors),
            "error_sample": errors[0] if errors else "",
            "recall@5": round(recall, 4),
            "mrr@5": round(mrr, 4),
            "hit@1": round(hit1, 4),
            "unanswerable_top1_score": (round(sum(r["top1_score"] for r in unans) / len(unans), 4) if unans else None),
            "latency_avg_ms": round(sum(lat) / len(lat), 1) if lat else None,
            "latency_p50_ms": round(statistics.median(lat), 1) if lat else None,
            "extra_api_calls": EXTRA_API_CALLS[route],
            "acl_violations": sum(1 for r in rows if r["acl_violation"]),
        }

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "index_built_at": index.built_at,
        "embedding_model": index.embedding_model,
        "question_count": len(questions),
        "top_k": TOP_K,
        "summary": summary,
        "details": raw,
    }


def main() -> int:
    # 先确认 key 可用，避免跑一半全是失败
    if not SiliconFlowEmbedder().available or not SiliconFlowReranker().available:
        print("[错误] SILICONFLOW_API_KEY 为空，无法做 4 路实测")
        return 1

    questions = load_questions()
    print(f"题目数: {len(questions)}（可回答 {sum(1 for q in questions if q['answerable'])}）")

    raw, index = run_all(questions)
    report = summarize(questions, raw, index)

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        "\n| 路线 | recall@5 | MRR@5 | hit@1 | 无答案题 top1 均分 | 平均耗时(ms) | 额外 API 调用 / 次 | 失败数 | ACL 越权 |")
    print("|---|---|---|---|---|---|---|---|---| ")
    for route in ROUTES:
        s = report["summary"][route]
        print(
            f"| {route} | {s['recall@5']: .3f} | {s['mrr@5']: .3f} | {s['hit@1']: .3f} | "
            f"{s['unanswerable_top1_score']} | {s['latency_avg_ms']} | {s['extra_api_calls']} | "
            f"{s['errors']} | {s['acl_violations']} | "
        )
    for route in ROUTES:
        s = report["summary"][route]
        if s["errors"]:
            print(f"[{route}] 失败 {s['errors']} 题，示例: {s['error_sample']}")
    print(f"\n明细已写入: {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
