from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from backend.config import SETTINGS

SECTION_RE = re.compile(r"^##\s+([a-zA-Z0-9_-]+)\s*\|\s*(.+?)\s*$")
CHAPTER_RE = re.compile(r"^#\s+(.+?)\s*$")
FIELD_RE = re.compile(r"^-\s*\*\*(.+?)\*\*\s*[:：]\s*(.+?)\s*$")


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


def load_all_notes(notes_dir: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """实时加载全部章节 Markdown 笔记（0 RAG，编辑文件立刻生效）。"""
    folder = Path(notes_dir) if notes_dir is not None else SETTINGS.notes_dir
    result: dict[str, dict[str, Any]] = {}
    if not folder.exists():
        return result
    for md_file in sorted(folder.glob("*.md")):
        for note in _parse_note_file(md_file):
            result[note["id"]] = note
    return result


def get_note_by_id(note_id: str, notes_dir: Path | str | None = None) -> dict[str, Any] | None:
    return load_all_notes(notes_dir).get(note_id)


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
    max_chapters: int = 3,
    notes_dir: Path | str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """
    0 RAG 多标签动态拼装：
    根据显式 note_ids + 前置知识点多标签命中跨章 1–3 份章节 Markdown 笔记，防止跨章漏结论。
    返回 (injected_markdown, matched_notes_list)
    """
    all_notes = load_all_notes(notes_dir)
    tags_set = {t.strip() for t in (prereq_tags or []) if t.strip()}
    explicit_ids = [nid.strip() for nid in (note_ids or []) if nid.strip()]

    matched: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    chosen_chapters: set[str] = set()

    # 1. 优先加入显式绑定的 note_ids
    for nid in explicit_ids:
        note = all_notes.get(nid)
        if note and nid not in seen_ids:
            if len(chosen_chapters) < max_chapters or note["chapter_file"] in chosen_chapters:
                matched.append(note)
                seen_ids.add(nid)
                chosen_chapters.add(note["chapter_file"])

    # 2. 按前置多标签动态补充跨章笔记（最多覆盖 max_chapters 份章节 Markdown）
    scored: list[tuple[int, dict[str, Any]]] = []
    for note in all_notes.values():
        if note["id"] in seen_ids:
            continue
        overlap = len(tags_set.intersection(set(note.get("tags", []))))
        if overlap > 0:
            scored.append((overlap, note))

    scored.sort(key=lambda item: (-item[0], item[1]["chapter_file"], item[1]["id"]))
    for _, note in scored:
        if note["chapter_file"] not in chosen_chapters and len(chosen_chapters) >= max_chapters:
            continue
        matched.append(note)
        seen_ids.add(note["id"])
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

    # 若已存在则就地替换
    for md_file in sorted(folder.glob("*.md")):
        raw = md_file.read_text(encoding="utf-8")
        if section_pattern.search(raw):
            updated = section_pattern.sub(new_block + "\n", raw, count=1).rstrip() + "\n"
            md_file.write_text(updated, encoding="utf-8")
            return get_note_by_id(clean_id, folder) or {"id": clean_id, "title": title, "chapter_file": md_file.name}

    # 否则追加到 ai_custom_notes.md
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
