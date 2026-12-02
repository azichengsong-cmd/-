"""RawDoc → Chunk：按段落切片，代码块/表格视为原子单元。"""
from __future__ import annotations

import re

from .types import Chunk, RawDoc

_CODE_FENCE_RE = re.compile(r"^\s*```")
# 题号行：``1.`` / ``2、`` / ``3)``，允许缩进。面试题库大多一题一段，
# 以题号为边界切分能保证每块从完整题目开始，不会再出现从半句/半个单词切入的情况。
_QA_LINE_RE = re.compile(r"^\s*\d+\s*[.、．)）]\s+")
# 硬切时的优先断点：句末标点 / 换行。
_HARD_CUT_RE = re.compile(r"[。！？；!?;]|\n")


def _iter_blocks(text: str) -> list[str]:
    """把正文切成“题块”：空行或题号行开始新块。"""
    blocks: list[str] = []
    buf: list[str] = []
    for ln in text.splitlines():
        if not ln.strip():
            if buf:
                blocks.append("\n".join(buf).strip())
                buf = []
            continue
        if buf and _QA_LINE_RE.match(ln):
            blocks.append("\n".join(buf).strip())
            buf = [ln]
            continue
        buf.append(ln)
    if buf:
        blocks.append("\n".join(buf).strip())
    return [b for b in blocks if b]


def _hard_split(text: str, max_chars: int) -> list[str]:
    """超长题块按句末标点优先切，实在没有标点才按字符硬切。"""
    out: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + max_chars, n)
        if end < n:
            window = text[start:end]
            cut = -1
            for m in _HARD_CUT_RE.finditer(window):
                cut = m.end()
            if cut > max_chars // 3:
                end = start + cut
        piece = text[start:end].strip()
        if piece:
            out.append(piece)
        start = end
    return out


def _split_plain_text(text: str, max_chars: int) -> list[str]:
    """按题块 / 段落打包，保证每段 <= max_chars。"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    out: list[str] = []
    buf = ""
    for p in _iter_blocks(text):
        if len(buf) + len(p) + 2 <= max_chars:
            buf = f"{buf}\n\n{p}" if buf else p
            continue
        if buf:
            out.append(buf)
            buf = ""
        if len(p) <= max_chars:
            buf = p
            continue
        out.extend(_hard_split(p, max_chars))
    if buf:
        out.append(buf)
    return out


def _split_with_code_blocks(text: str, max_chars: int) -> list[str]:
    """代码块当原子单元；单块超过 max_chars*2 时截断并追加 [截断] 标记。"""
    lines = text.splitlines()
    parts: list[str] = []
    buf_lines: list[str] = []
    in_code = False
    code_buf: list[str] = []

    def flush_plain() -> None:
        nonlocal buf_lines
        if not buf_lines:
            return
        chunk_text = "\n".join(buf_lines).strip()
        if chunk_text:
            parts.extend(_split_plain_text(chunk_text, max_chars))
        buf_lines = []

    for ln in lines:
        if _CODE_FENCE_RE.match(ln):
            if in_code:
                code_buf.append(ln)
                block = "\n".join(code_buf)
                if len(block) > max_chars * 2:
                    block = block[: max_chars * 2].rstrip() + "\n[截断]\n```"
                parts.append(block)
                code_buf = []
                in_code = False
            else:
                flush_plain()
                code_buf = [ln]
                in_code = True
            continue
        if in_code:
            code_buf.append(ln)
        else:
            buf_lines.append(ln)
    if in_code and code_buf:
        block = "\n".join(code_buf)
        if len(block) > max_chars * 2:
            block = block[: max_chars * 2].rstrip() + "\n[截断]"
        parts.append(block)
    flush_plain()
    return [p for p in parts if p.strip()]


def chunk_doc(doc: RawDoc, max_chars: int = 800) -> list[Chunk]:
    """对一个 RawDoc 做切片，产出带顺序号的 Chunk 列表。"""
    out: list[Chunk] = []
    ord_counter = 0
    for sec in doc.sections:
        pieces = _split_with_code_blocks(sec.text or "", max_chars)
        for piece in pieces:
            out.append(
                Chunk(
                    section_path=sec.section_path,
                    text=piece,
                    ord=ord_counter,
                    page=sec.page,
                    origin=sec.origin,
                    attachments=list(sec.attachments),
                )
            )
            ord_counter += 1
    return out


__all__ = ["chunk_doc"]
