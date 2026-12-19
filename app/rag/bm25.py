"""
BM25 检索：中文连续汉字切二元组 + 英文/数字按词；按可见性子集单独建索引。
候选池由调用方按 ACL 过滤后传入，这里不再做可见性判断。
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from app.rag.loader import Chunk

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9]+")

# 高频疑问/口语二元组：它们在少数文档里出现，idf 偏高，会干扰真实关键词
STOPWORDS = {"怎么", "什么", "如何", "可以", "是否", "哪些", "哪个", "多少", "请问", "一下", "需要", "能否", "我们",
             "你们", "这个", "那个", }


def tokenize(text: str) -> list[str]:
    """中文按字符二元组切分（单字保留单字），英文/数字按词切分。"""
    lowered = text.lower()
    tokens: list[str] = _WORD_RE.findall(lowered)
    for run in _CJK_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return [token for token in tokens if token not in STOPWORDS]


class BM25Index:
    def __init__(self, chunks: list[Chunk], k1: float = 1.5, b: float = 0.75) -> None:
        self.chunks = list(chunks)
        self.k1 = k1
        self.b = b
        self._term_freqs: list[Counter[str]] = []
        self._doc_lens: list[int] = []
        df: Counter[str] = Counter()

        for chunk in self.chunks:
            # 标题 + 正文一起建词频：标题通常就是用户会问到的关键词
            tokens = tokenize(f"{chunk.heading}\n{chunk.text}")
            tf = Counter(tokens)
            self._term_freqs.append(tf)
            self._doc_lens.append(len(tokens))
            df.update(tf.keys())

        n = len(self.chunks)
        self._avgdl = (sum(self._doc_lens) / n) if n else 0.0
        # BM25 idf 的 +1 平滑写法，保证非负
        self._idf: dict[str, float] = {
            term: math.log(1 + (n - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }

    def search(self, query: str, top_k: int = 5) -> list[tuple[Chunk, float]]:
        """返回 [(Chunk, score),...]，按分数降序；空结果返回 []。"""
        if not self.chunks or top_k <= 0:
            return []

        # 查询词去重：避免同一个词在长问题里重复出现被重复加分
        query_terms = set(tokenize(query))
        scores: dict[int, float] = defaultdict(float)

        for term in query_terms:
            idf = self._idf.get(term)
            if idf is None:
                continue
            for idx, tf in enumerate(self._term_freqs):
                freq = tf.get(term, 0)
                if not freq:
                    continue
                dl = self._doc_lens[idx]
                denom = freq + self.k1 * (1 - self.b + self.b * dl / self._avgdl)
                scores[idx] += idf * freq * (self.k1 + 1) / denom

        # 分数相同按块下标排，保证结果稳定
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:top_k]
        return [(self.chunks[idx], float(score)) for idx, score in ranked]
