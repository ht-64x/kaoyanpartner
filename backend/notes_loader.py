from __future__ import annotations

import json
import os
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.config import SETTINGS

SECTION_RE = re.compile(r"^##\s+([a-zA-Z0-9_-]+)\s*\|\s*(.+?)\s*$")
CHAPTER_RE = re.compile(r"^#\s+(.+?)\s*$")
FIELD_RE = re.compile(r"^-\s*\*\*(.+?)\*\*\s*[:：]\s*(.+?)\s*$")
_PAGE_SUFFIX_RE = re.compile(r"[（(]p\d+[）)]\s*$")
_LATEX_CMD_RE = re.compile(r"\\([a-zA-Z]{2,})")
_ASCII_WORD_RE = re.compile(r"[a-zA-Z0-9]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fa5]{2,}")
_STOP_TOKENS = {
    "frac", "dfrac", "left", "right", "lim", "limits", "to", "infty",
    "cdot", "quad", "qquad", "text", "mathrm", "begin", "end", "aligned",
    "函数", "定义", "概念", "公式", "定理", "性质", "方法", "计算", "题型",
    "结论", "课堂", "导入", "教材", "知识", "框架", "注意", "常用", "基本",
    "求解", "判断", "证明", "例题", "应用", "问题", "关系", "条件",
}


@dataclass
class NotesIndex:
    signature: tuple[tuple[str, int, int], ...]
    notes_by_id: dict[str, dict[str, Any]]
    by_tag: dict[str, list[str]]
    by_token: dict[str, list[str]]
    by_chapter: dict[str, list[str]]
    tag_counts: dict[str, int]


_NOTES_INDEX_CACHE: dict[str, NotesIndex] = {}
# P2：倒排索引重建加锁，避免并发请求同时重建并交错写入 _index.json
_NOTES_INDEX_LOCK = threading.Lock()


def _extract_tokens(text: str) -> set[str]:
    """提取轻量倒排索引词项（LaTeX 命令 + 英文/数字词 + 中文 2~3 字切片）。"""
    raw = (text or "").lower()
    if not raw:
        return set()
    tokens: set[str] = set()
    for cmd in _LATEX_CMD_RE.findall(raw):
        if cmd not in _STOP_TOKENS:
            tokens.add(cmd)
    for word in _ASCII_WORD_RE.findall(raw):
        if word not in _STOP_TOKENS and len(word) <= 24:
            tokens.add(word)
    for run in _CJK_RUN_RE.findall(raw):
        if len(run) <= 6 and run not in _STOP_TOKENS:
            tokens.add(run)
        limit = min(len(run), 24)
        for i in range(limit - 1):
            g2 = run[i : i + 2]
            if g2 not in _STOP_TOKENS:
                tokens.add(g2)
            if i + 3 <= limit:
                g3 = run[i : i + 3]
                if g3 not in _STOP_TOKENS:
                    tokens.add(g3)
    return tokens


def _normalize_title(title: str) -> str:
    return _PAGE_SUFFIX_RE.sub("", (title or "").strip()).strip().lower()


def _parse_note_file(md_path: Path) -> list[dict[str, Any]]:
    text = md_path.read_text(encoding="utf-8")
    chapter = md_path.stem
    notes: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        ch_match = CHAPTER_RE.match(line)
        if ch_match and not line.startswith("##"):
            chapter = ch_match.group(1).replace("· 课堂二级结论与独门方法", "").strip()
            continue

        sec_match = SECTION_RE.match(line)
        if sec_match:
            if current:
                notes.append(current)
            current = {
                "id": sec_match.group(1).strip(),
                "title": sec_match.group(2).strip(),
                "chapter": chapter,
                "chapter_file": md_path.name,
                "tags": [],
                "trigger": "",
                "formula": "",
                "counter": "",
            }
            continue

        if current:
            f_match = FIELD_RE.match(line)
            if f_match:
                key = f_match.group(1).strip()
                val = f_match.group(2).strip()
                if "标签" in key:
                    current["tags"] = [t.strip() for t in re.split(r"[,，、]", val) if t.strip()]
                elif "触发" in key or "适用" in key:
                    current["trigger"] = val
                elif "公式" in key or "口诀" in key:
                    current["formula"] = val
                elif "反例" in key:
                    current["counter"] = val

    if current:
        notes.append(current)
    return notes


def _compute_dir_signature(folder: Path) -> tuple[list[Path], tuple[tuple[str, int, int], ...]]:
    files = sorted(folder.glob("*.md"))
    sig = tuple((f.name, f.stat().st_size, f.stat().st_mtime_ns) for f in files)
    return files, sig


def _write_index_summary(folder: Path, idx: NotesIndex) -> None:
    """落盘轻量索引摘要（仅元数据与标签统计），方便核查且不影响 Markdown 源真理。"""
    try:
        top_tags = dict(Counter(idx.tag_counts).most_common(120))
        payload = {
            "version": 1,
            "total_notes": len(idx.notes_by_id),
            "files": {name: {"size": sz, "mtime_ns": mt} for name, sz, mt in idx.signature},
            "chapters": {k: len(v) for k, v in idx.by_chapter.items()},
            "unique_tokens": len(idx.by_token),
            "top_tags": top_tags,
        }
        # 原子写入：先写 tmp 再 os.replace，避免并发读到半截 JSON
        target = folder / "_index.json"
        tmp_path = folder / f"_index.json.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, target)
    except Exception:
        pass


def get_notes_index(notes_dir: Path | str | None = None) -> NotesIndex:
    """获取基于文件 mtime/size 缓存的二级结论倒排索引（编辑 .md 自动重建）。"""
    folder = (Path(notes_dir) if notes_dir is not None else SETTINGS.notes_dir).resolve()
    key = str(folder)
    if not folder.exists():
        return NotesIndex(signature=(), notes_by_id={}, by_tag={}, by_token={}, by_chapter={}, tag_counts={})

    files, sig = _compute_dir_signature(folder)
    cached = _NOTES_INDEX_CACHE.get(key)
    if cached is not None and cached.signature == sig:
        return cached

    with _NOTES_INDEX_LOCK:
        cached = _NOTES_INDEX_CACHE.get(key)
        if cached is not None and cached.signature == sig:
            return cached
        files, sig = _compute_dir_signature(folder)
        notes_by_id: dict[str, dict[str, Any]] = {}
        by_tag_dd: dict[str, list[str]] = defaultdict(list)
        by_token_dd: dict[str, list[str]] = defaultdict(list)
        by_chapter_dd: dict[str, list[str]] = defaultdict(list)
        tag_counts: Counter[str] = Counter()

        for md_file in files:
            for note in _parse_note_file(md_file):
                nid = note["id"]
                notes_by_id[nid] = note

        for nid, note in notes_by_id.items():
            by_chapter_dd[note["chapter_file"]].append(nid)
            for t in note.get("tags", []):
                norm = t.strip().lower()
                if norm:
                    by_tag_dd[norm].append(nid)
                    tag_counts[norm] += 1
            token_src = " ".join(
                [
                    note.get("title", ""),
                    " ".join(note.get("tags", [])),
                    note.get("trigger", ""),
                ]
            )
            for tok in _extract_tokens(token_src):
                by_token_dd[tok].append(nid)

        idx = NotesIndex(
            signature=sig,
            notes_by_id=notes_by_id,
            by_tag=dict(by_tag_dd),
            by_token=dict(by_token_dd),
            by_chapter=dict(by_chapter_dd),
            tag_counts=dict(tag_counts),
        )
        _NOTES_INDEX_CACHE[key] = idx
        _write_index_summary(folder, idx)
        return idx


def load_all_notes(notes_dir: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """实时获取全部章节 Markdown 笔记（经文件签名缓存的 0-RAG 索引）。"""
    return get_notes_index(notes_dir).notes_by_id


def get_note_by_id(note_id: str, notes_dir: Path | str | None = None) -> dict[str, Any] | None:
    return get_notes_index(notes_dir).notes_by_id.get(note_id)


def search_notes_index(
    query: str | None = None,
    *,
    limit: int = 8,
    include_body: bool = False,
    notes_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """
    通过倒排索引毫秒级检索二级结论：
    - 默认 include_body=False 只返回轻量索引项（id / title / tags / chapter / score），节省上下文 token；
    - 需要完整公式/触发条件/反例时，再按 note_id 调用 get_note_by_id 精准读取。
    """
    idx = get_notes_index(notes_dir)
    if not idx.notes_by_id:
        return []

    def _pack(note: dict[str, Any], score: int = 0) -> dict[str, Any]:
        if include_body:
            return {**note, "score": score}
        return {
            "id": note["id"],
            "title": note["title"],
            "tags": note.get("tags", []),
            "chapter": note.get("chapter", ""),
            "chapter_file": note.get("chapter_file", ""),
            "score": score,
        }

    q = (query or "").strip()
    if not q:
        items = list(idx.notes_by_id.values())[:limit]
        return [_pack(n, 0) for n in items]

    ql = q.lower()
    if ql in idx.notes_by_id:
        return [_pack(idx.notes_by_id[ql], 100)]

    scores: Counter[str] = Counter()
    for nid in idx.by_tag.get(ql, []):
        scores[nid] += 12
    for tok in _extract_tokens(q):
        postings = idx.by_token.get(tok)
        if not postings:
            continue
        # 稀有词权重更高（简易 IDF）
        weight = 4 if len(postings) <= 30 else (2 if len(postings) <= 150 else 1)
        for nid in postings:
            scores[nid] += weight

    # 补充精确标题/标签子串匹配（仅对倒排未命中或候选不足时提权）
    if len(scores) < limit:
        for nid, note in idx.notes_by_id.items():
            if ql in note["title"].lower() or any(ql in t.lower() for t in note.get("tags", [])):
                scores[nid] += 8

    ranked = sorted(
        scores.items(),
        key=lambda item: (-item[1], idx.notes_by_id[item[0]]["id"]),
    )
    out: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    for nid, sc in ranked:
        note = idx.notes_by_id[nid]
        nt = _normalize_title(note["title"])
        if nt in seen_titles:
            continue
        seen_titles.add(nt)
        out.append(_pack(note, sc))
        if len(out) >= limit:
            break
    return out


def format_note_markdown(note: dict[str, Any]) -> str:
    return (
        f"### 《{note['title']}》（id: {note['id']}，{note['chapter']}）\n"
        f"- 触发特征 / 适用条件：{note['trigger']}\n"
        f"- 核心公式 / 口诀：{note['formula']}\n"
        f"- 典型反例：{note['counter']}"
    )


def assemble_notes_for_problem(
    prereq_tags: list[str] | None = None,
    note_ids: list[str] | None = None,
    *,
    problem_stem: str | None = None,
    max_chapters: int = 3,
    max_notes: int = 5,
    notes_dir: Path | str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """
    基于轻量倒排索引的 0-RAG 按需拼装：
    仅检索并注入最相关的 1~max_notes 条二级结论（严禁一口气全量注入）。
    返回 (injected_markdown, matched_notes_list)
    """
    idx = get_notes_index(notes_dir)
    all_notes = idx.notes_by_id
    explicit_ids = [nid.strip() for nid in (note_ids or []) if nid.strip()]

    matched: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    chosen_chapters: set[str] = set()

    # 1. 优先加入显式绑定的 note_ids
    for nid in explicit_ids:
        note = all_notes.get(nid)
        if note and nid not in seen_ids:
            if len(chosen_chapters) < max_chapters or note["chapter_file"] in chosen_chapters:
                matched.append(note)
                seen_ids.add(nid)
                seen_titles.add(_normalize_title(note["title"]))
                chosen_chapters.add(note["chapter_file"])

    # 2. 倒排索引打分（标签精确命中 + 题干数学词项/LaTeX 命令匹配，稀有词权重更高）
    scores: Counter[str] = Counter()
    for tag in (prereq_tags or []):
        tn = tag.strip().lower()
        if not tn:
            continue
        for nid in idx.by_tag.get(tn, []):
            if nid not in seen_ids:
                scores[nid] += 10
        for tok in _extract_tokens(tn):
            postings = idx.by_token.get(tok)
            if postings and len(postings) <= 250:
                weight = 3 if len(postings) <= 40 else 1
                for nid in postings:
                    if nid not in seen_ids:
                        scores[nid] += weight

    if problem_stem:
        for tok in _extract_tokens(problem_stem):
            postings = idx.by_token.get(tok)
            if not postings or len(postings) > 200:
                continue
            weight = 4 if len(postings) <= 30 else 2
            for nid in postings:
                if nid not in seen_ids:
                    scores[nid] += weight

    ranked = sorted(
        scores.items(),
        key=lambda item: (-item[1], all_notes[item[0]]["id"]),
    )
    for nid, _sc in ranked:
        if len(matched) >= max_notes:
            break
        note = all_notes[nid]
        nt = _normalize_title(note["title"])
        if nt in seen_titles:
            continue
        if note["chapter_file"] not in chosen_chapters and len(chosen_chapters) >= max_chapters:
            continue
        matched.append(note)
        seen_ids.add(nid)
        seen_titles.add(nt)
        chosen_chapters.add(note["chapter_file"])

    if not matched:
        return "（本题暂未命中特定课堂二级结论，请严格按老师原版解析拆解并标注“常规变形”）", []

    md_text = "\n\n".join(format_note_markdown(n) for n in matched)
    return md_text, matched


def _render_note_section(
    note_id: str,
    title: str,
    tags: list[str],
    trigger: str,
    formula: str,
    counter: str,
) -> str:
    tags_str = ", ".join(t.strip() for t in tags if t.strip()) or "定制笔记"
    return (
        f"## {note_id} | {title.strip()}\n"
        f"- **标签**: {tags_str}\n"
        f"- **触发特征 / 适用条件**: {trigger.strip()}\n"
        f"- **核心公式 / 口诀**: {formula.strip()}\n"
        f"- **典型反例**: {counter.strip()}\n"
    )


def upsert_note(
    note_id: str,
    title: str,
    tags: list[str],
    trigger: str,
    formula: str,
    counter: str,
    *,
    chapter: str = "AI 定制二级结论",
    notes_dir: Path | str | None = None,
) -> dict[str, Any]:
    """新增或就地更新 0-RAG 静态《课堂二级结论》Markdown 笔记。"""
    folder = Path(notes_dir) if notes_dir is not None else SETTINGS.notes_dir
    folder.mkdir(parents=True, exist_ok=True)
    clean_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", (note_id or "").strip().lower()).strip("-")
    if not clean_id:
        clean_id = "note-custom"
    if not clean_id.startswith("note-"):
        clean_id = f"note-{clean_id}"

    new_block = _render_note_section(clean_id, title, tags, trigger, formula, counter)
    section_pattern = re.compile(
        rf"(?ms)^##\s+{re.escape(clean_id)}\s*\|.*?(?=^##\s+|\Z)"
    )

    for md_file in sorted(folder.glob("*.md")):
        raw = md_file.read_text(encoding="utf-8")
        if section_pattern.search(raw):
            updated = section_pattern.sub(new_block + "\n", raw, count=1).rstrip() + "\n"
            md_file.write_text(updated, encoding="utf-8")
            return get_note_by_id(clean_id, folder) or {"id": clean_id, "title": title, "chapter_file": md_file.name}

    target = folder / "ai_custom_notes.md"
    if target.exists():
        raw = target.read_text(encoding="utf-8").rstrip()
        target.write_text(f"{raw}\n\n{new_block}", encoding="utf-8")
    else:
        target.write_text(f"# {chapter} · 课堂二级结论与独门方法\n\n{new_block}", encoding="utf-8")
    return get_note_by_id(clean_id, folder) or {"id": clean_id, "title": title, "chapter_file": target.name}


def delete_note(note_id: str, notes_dir: Path | str | None = None) -> bool:
    """按 note_id 删除 0-RAG 静态《课堂二级结论》笔记条目。"""
    folder = Path(notes_dir) if notes_dir is not None else SETTINGS.notes_dir
    if not folder.exists():
        return False
    section_pattern = re.compile(
        rf"(?ms)^##\s+{re.escape(note_id.strip())}\s*\|.*?(?=^##\s+|\Z)"
    )
    for md_file in sorted(folder.glob("*.md")):
        raw = md_file.read_text(encoding="utf-8")
        if section_pattern.search(raw):
            cleaned = section_pattern.sub("", raw, count=1)
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip() + "\n"
            md_file.write_text(cleaned, encoding="utf-8")
            return True
    return False
