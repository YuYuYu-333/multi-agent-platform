"""
知识库加载与切块：Markdown + YAML frontmatter → 校验 → 按标题切块。
每篇文档必须先过 frontmatter 校验：
- 必填 title / visibility / tags / updated
- visibility 必须与所在目录名一致（防止放错目录导致越权）
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from app.rag.scopes import VISIBILITIES

MAX_CHUNK_CHARS = 500  # 单块上限（字符）
CHUNK_OVERLAP_CHARS = 80  # 超长段滑窗重叠

# 只认 ## 和 ### 作为分节标题；视为文档标题之外的普通文本忽略
_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$")


class KnowledgeFormatError(ValueError):
    """知识库文档格式错误（缺 frontmatter、visibility 不一致等）。"""


@dataclass(frozen=True)
class Chunk:
    """一个可检索的知识块。"""
    chunk_id: str  # 确定性 id：source # heading#序号
    source: str  # 相对路径，如 customer / 退货政策.md
    title: str
    visibility: str
    heading: str  # 所在章节标题，如「七天无理由退货」或「标题 > 小节」
    text: str
    content_hash: str  # 文本 sha256 前 16 位，用于增量重建判断是否变化
    updated: str
    tags: tuple[str, ...]


    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["tags"] = list(self.tags)
        return data


def _parse_frontmatter(raw: str, source: str) -> tuple[dict[str, Any], str]:
    """拆分 --- 包裹的 YAML frontmatter 与正文，并校验必填字段。"""
    text = raw.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise KnowledgeFormatError(f"{source}: 缺少 YAML frontmatter")

    end = text.find("\n---\n", 4)
    if end == -1:
        raise KnowledgeFormatError(f"{source}: frontmatter 未闭合")

    header = text[4:end]
    body = text[end + len("\n---\n"):]

    try:
        meta = yaml.safe_load(header)
    except yaml.YAMLError as exc:
        raise KnowledgeFormatError(f"{source}: frontmatter YAML 解析失败: {exc}") from None

    if not isinstance(meta, dict):
        raise KnowledgeFormatError(f"{source}: frontmatter 必须是键值对")

    for key in ("title", "visibility", "tags", "updated"):
        if key not in meta or meta[key] in (None, ""):
            raise KnowledgeFormatError(f"{source}: 缺少必填字段 {key}")

    if meta["visibility"] not in VISIBILITIES:
        raise KnowledgeFormatError(f"{source}: 非法 visibility = {meta['visibility']!r}")

    if not isinstance(meta["tags"], list) or not all(isinstance(t, str) for t in meta["tags"]):
        raise KnowledgeFormatError(f"{source}: tags 必须是字符串列表")

    # PyYAML 会把 2026-11-20 解析成 date，这里统一转回字符串
    updated = meta["updated"]
    if not isinstance(updated, (str, date)):
        raise KnowledgeFormatError(f"{source}: updated 必须是日期字符串")

    meta = dict(meta)
    meta["title"] = str(meta["title"])
    meta["updated"] = updated.isoformat() if isinstance(updated, date) else str(updated)
    return meta, body.strip()


def _split_sections(body: str) -> list[tuple[str, str]]:
    """按 ## / ### 把正文切成 (heading, text) 列表。

    ### 会挂到当前最近的 ##
    下面，形成「父标题 > 子标题」； 第一个标题之前的内容记为「概述」。
    """
    sections: list[tuple[str, str]] = []
    h2 = ""
    current_heading = "概述"
    buffer: list[str] = []

    def flush() -> None:
        text = "\n".join(buffer).strip()
        if text:
            sections.append((current_heading, text))
        buffer.clear()

    for line in body.split("\n"):
        match = _HEADING_RE.match(line)
        if match:
            flush()
            level, title = match.group(1), match.group(2)
            if level == "##":
                h2 = title
                current_heading = title
            else:  # ###
                current_heading = f"{h2} > {title}" if h2 else title
        else:
            buffer.append(line)
    flush()
    return sections


def _split_long_text(text: str) -> list[str]:
    """超长段按固定窗口切分，优先在句号/换行处断开，相邻窗口保留重叠。"""
    if len(text) <= MAX_CHUNK_CHARS:
        return [text]

    parts: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + MAX_CHUNK_CHARS, n)
        if end < n:
            # 在窗口后半段找最近的句号或换行，避免把句子拦腰截断
            cut = -1
            for sep in ("。", "\n"):
                pos = text.rfind(sep, start + MAX_CHUNK_CHARS // 2, end)
                cut = max(cut, pos + len(sep) if pos != -1 else -1)
            if cut != -1:
                end = cut
        piece = text[start:end].strip()
        if piece:
            parts.append(piece)
        if end >= n:
            break
        start = max(end - CHUNK_OVERLAP_CHARS, start + 1)  # 保证一定前进
    return parts


def load_file(path: Path, knowledge_dir: Path) -> list[Chunk]:
    """加载单个 Markdown 文件并切成 Chunk 列表。"""
    source = path.relative_to(knowledge_dir).as_posix()
    dir_visibility = source.split("/", 1)[0]
    # 第一级目录名即可见性

    meta, body = _parse_frontmatter(path.read_text(encoding="utf-8"), source)

    # 核心校验：frontmatter 的 visibility 必须和目录一致
    if meta["visibility"] != dir_visibility:
        raise KnowledgeFormatError(f"{source}: visibility = {meta['visibility']!r} 与目录 {dir_visibility!r} 不一致")

    chunks: list[Chunk] = []
    for heading, section_text in _split_sections(body):
        for part_idx, piece in enumerate(_split_long_text(section_text)):
            # 同一标题下多段用序号区分；content_hash 只看文本本身
            chunk_id = f"{source}#{heading}#{part_idx}"
            chunks.append(
                Chunk(
                    chunk_id=chunk_id,
                    source=source,
                    title=meta["title"],
                    visibility=meta["visibility"],
                    heading=heading,
                    text=piece,
                    content_hash=hashlib.sha256(piece.encode("utf-8")).hexdigest()[:16],
                    updated=meta["updated"],
                    tags=tuple(meta["tags"]),
                )
            )
    return chunks


def load_knowledge(knowledge_dir: Path) -> list[Chunk]:
    """加载整个知识库目录（public / customer / admin 三个子目录）。"""
    knowledge_dir = Path(knowledge_dir)
    if not knowledge_dir.is_dir():
        raise KnowledgeFormatError(f"知识库目录不存在: {knowledge_dir}")

    chunks: list[Chunk] = []
    for visibility in VISIBILITIES:
        subdir = knowledge_dir / visibility
        if not subdir.is_dir():
            continue
        # 排序保证每次加载顺序确定
        for path in sorted(subdir.rglob("*.md")):
            chunks.extend(load_file(path, knowledge_dir))
    return chunks
