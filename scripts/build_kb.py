"""
构建知识库索引：加载 Markdown → 校验 → 切块 → 向量化（可降级）→ 写 data/kb_index.json。
用法:
python scripts/build_kb.py            # 增量：文本没变的块复用旧向量
python scripts/build_kb.py --rebuild  # 全量重新向量化
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rag.index import DEFAULT_INDEX_PATH, DEFAULT_KNOWLEDGE_DIR, build_index
from app.rag.loader import KnowledgeFormatError


def main() -> int:
    parser = argparse.ArgumentParser(description="构建分级知识库索引")
    parser.add_argument("--rebuild", action="store_true", help="忽略旧索引缓存，全量重建")
    parser.add_argument("--knowledge-dir", type=Path, default=DEFAULT_KNOWLEDGE_DIR)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX_PATH)
    args = parser.parse_args()

    try:
        stats = build_index(args.knowledge_dir, args.index, force=args.rebuild)
    except KnowledgeFormatError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    print(f"文档数: {stats.doc_count}  块数: {stats.chunk_count}")
    print(
        f"向量模型: {stats.embedding_model or '无（BM25-only）'} "
        f"新嵌入: {stats.embedded}  复用: {stats.reused}"
    )
    if stats.degraded:
        print(f"[降级] {stats.degraded_reason}")
    print(f"索引已写入: {stats.index_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
