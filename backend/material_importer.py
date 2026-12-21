from __future__ import annotations

import asyncio
import json
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from backend.config import SETTINGS
from backend.db import ensure_knowledge_node, ensure_schema, insert_problem, list_nodes
from backend.importer import FIXED_NODES, import_jsonl, seed_fixed_nodes
from backend.llm_client import encode_image_to_data_url, llm_client
from backend.notes_loader import _parse_note_file, load_all_notes
from backend.prompts import build_bridge_tagger_prompt
from backend.tiku_bridge import convert_bundle_to_jsonl_async, ingest_pdf_via_jiajiao_async

_SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fa5_-]+")
_STANDARD_NOTE_HEAD_RE = re.compile(r"^##\s+[a-zA-Z0-9_-]+\s*\|", re.MULTILINE)
_Q_SPLIT_RE = re.compile(r"(?m)(?=^\s*\d{1,3}\s*[.．、）)])")


def _safe_stem(filename: str, fallback: str) -> str:
    stem = Path(filename or fallback).stem
    cleaned = _SAFE_STEM_RE.sub("_", stem).strip("_")[:40]
    return cleaned or fallback


def _unique_path(folder: Path, base_name: str, suffix: str) -> Path:
    """首次保持干净文件名，同名重复导入时自动追加序号防静默覆盖。"""
    cand = folder / f"{base_name}{suffix}"
    if not cand.exists():
        return cand
    idx = 2
    while True:
        alt = folder / f"{base_name}_{idx}{suffix}"
        if not alt.exists():
            return alt
        idx += 1


def _render_pdf_pages_as_data_urls(pdf_path: Path, max_pages: int = 6, dpi: int = 150) -> list[str]:
    import fitz

    urls: list[str] = []
    with fitz.open(str(pdf_path)) as doc:
        for page in list(doc)[:max_pages]:
            pix = page.get_pixmap(dpi=dpi)
            urls.append(encode_image_to_data_url(pix.tobytes("png"), max_side=1600))
    return urls


def _extract_pdf_text(pdf_path: Path, max_chars: int = 18000) -> str:
    import fitz

    chunks: list[str] = []
    total = 0
    with fitz.open(str(pdf_path)) as doc:
        for page_idx, page in enumerate(doc, start=1):
            text = (page.get_text("text") or "").strip()
            if not text:
                continue
            piece = f"\n\n--- 第 {page_idx} 页 ---\n{text}"
            chunks.append(piece)
            total += len(piece)
            if total >= max_chars:
                break
    return "".join(chunks)[:max_chars].strip()


class ExtractedNoteItem(BaseModel):
    id: str
    title: str
    tags: list[str] = Field(default_factory=list)
    trigger: str
    formula: str
    counter: str


class ExtractedNotesPayload(BaseModel):
    chapter_title: str = "导入教材二级结论"
    notes: list[ExtractedNoteItem] = Field(min_length=1)


def _format_notes_md(chapter_title: str, notes: list[ExtractedNoteItem], prefix: str) -> str:
    lines = [f"# {chapter_title.strip()} · 课堂二级结论与独门方法", ""]
    for idx, n in enumerate(notes, start=1):
        raw_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", n.id.strip().lower()).strip("-")
        if not raw_id:
            raw_id = f"note-{prefix}-{idx}"
        if not raw_id.startswith("note-"):
            raw_id = f"note-{raw_id}"
        tags_str = ", ".join(t.strip() for t in n.tags if t.strip()) or "导入笔记"
        lines.extend(
            [
                f"## {raw_id} | {n.title.strip()}",
                f"- **标签**: {tags_str}",
                f"- **触发特征 / 适用条件**: {n.trigger.strip()}",
                f"- **核心公式 / 口诀**: {n.formula.strip()}",
                f"- **典型反例**: {n.counter.strip()}",
                "",
            ]
        )
    return "\n".join(lines).strip() + "\n"


async def import_textbook_material(
    filename: str,
    content_bytes: bytes,
    *,
    auto_extract: bool = True,
    notes_dir: Path | None = None,
) -> dict[str, Any]:
    """
    导入教材 / 课堂二级结论笔记（0 RAG 静态 Markdown 注入 data/notes/）。
    支持 .md / .txt / .pdf。
    """
    if not content_bytes:
        raise ValueError("上传文件内容为空")

    ext = Path(filename).suffix.lower()
    if ext not in (".md", ".txt", ".pdf"):
        raise ValueError(f"教材/笔记仅支持 .md / .txt / .pdf 格式，当前为: {ext or '未知'}")

    target_dir = notes_dir or SETTINGS.notes_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_stem(filename, "textbook")
    out_md = _unique_path(target_dir, f"user_{stem}", ".md")

    scanned_urls: list[str] = []
    if ext == ".pdf":
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(content_bytes)
            tmp_pdf = Path(tmp.name)
        try:
            raw_text = _extract_pdf_text(tmp_pdf)
            if len(raw_text.strip()) < 30 and auto_extract:
                scanned_urls = _render_pdf_pages_as_data_urls(tmp_pdf, max_pages=6, dpi=150)
        finally:
            tmp_pdf.unlink(missing_ok=True)
        if len(raw_text.strip()) < 30 and not scanned_urls:
            raise ValueError("未能从该 PDF 提取到文字（如为纯扫描图片 PDF，请勾选 AI 自动提炼以启用视觉识图）")
    else:
        try:
            raw_text = content_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            raw_text = content_bytes.decode("gb18030", errors="replace")

    if _STANDARD_NOTE_HEAD_RE.search(raw_text) and ext in (".md", ".txt"):
        # 已是标准 4 字段 Markdown 格式，直接落盘注入
        out_md.write_text(raw_text.strip() + "\n", encoding="utf-8")
        extracted_via_ai = False
    elif auto_extract:
        sys_prompt = (
            "你是考研数学教材提炼助手。请从用户上传的教材/笔记文本或扫描页图片中，提炼最具实战价值的"
            "「课堂二级结论与独门方法」（最多 12 条）。\n"
            "严格返回 JSON 对象（LaTeX 反斜杠双转义为 \\\\，行内公式用 $...$）：\n"
            '{"chapter_title": "章节或主题名", "notes": [{"id": "note-xxx", "title": "结论名称", '
            '"tags": ["标签1", "标签2"], "trigger": "触发特征/适用条件", "formula": "核心公式/口诀", "counter": "典型反例或禁忌"}]}'
        )
        if scanned_urls:
            user_content: str | list[dict[str, Any]] = [
                {"type": "text", "text": f"文件名：{filename}。这是纯扫描教材/讲义的前 {len(scanned_urls)} 页，请识读并提炼二级结论。"}
            ]
            for data_url in scanned_urls:
                user_content.append({"type": "image_url", "image_url": {"url": data_url}})
        else:
            user_content = raw_text[:16000]

        payload: ExtractedNotesPayload = await llm_client.chat_json(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_content},
            ],
            validator=ExtractedNotesPayload,
            retries=2,
            temperature=0.15,
            max_tokens=2200,
        )
        md_content = _format_notes_md(payload.chapter_title, payload.notes, stem[:12])
        out_md.write_text(md_content, encoding="utf-8")
        extracted_via_ai = True
    else:
        # 不做 AI 提炼，保存为单条原始参考笔记
        safe_id = f"note-{re.sub(r'[^a-zA-Z0-9_-]+', '-', stem.lower()).strip('-') or uuid.uuid4().hex[:6]}"
        snippet = raw_text.strip().replace("\n", " ")[:400]
        md_content = (
            f"# {stem} · 导入参考笔记\n\n"
            f"## {safe_id} | {stem}\n"
            f"- **标签**: 导入教材\n"
            f"- **触发特征 / 适用条件**: 查看本章节相关题目时参考\n"
            f"- **核心公式 / 口诀**: {snippet}\n"
            f"- **典型反例**: 使用前请核验题目适用前提\n"
        )
        out_md.write_text(md_content, encoding="utf-8")
        extracted_via_ai = False

    parsed = _parse_note_file(out_md)
    total_notes = len(load_all_notes(target_dir))
    return {
        "saved_file": f"data/notes/{out_md.name}",
        "notes_added": len(parsed),
        "note_titles": [n["title"] for n in parsed],
        "total_notes_count": total_notes,
        "extracted_via_ai": extracted_via_ai,
    }


def _split_native_pdf_into_items(pdf_path: Path, prefix: str, max_items: int = 30) -> list[dict[str, Any]]:
    """使用 PyMuPDF 按题号切分文字型 PDF；无文字层页面自动截图留存。"""
    import fitz

    img_dir = SETTINGS.problems_img_dir / prefix
    img_dir.mkdir(parents=True, exist_ok=True)

    items: list[dict[str, Any]] = []
    with fitz.open(str(pdf_path)) as doc:
        for pno, page in enumerate(doc, start=1):
            text = (page.get_text("text") or "").strip()
            if len(text) < 25:
                # 扫描页/纯图页：直接渲染为 180 DPI 题图，避免硬啃 OCR
                out_img = img_dir / f"{prefix}-p{pno:03d}.png"
                page.get_pixmap(dpi=180).save(str(out_img))
                items.append(
                    {
                        "id": f"{prefix}-p{pno:03d}",
                        "source": f"{prefix} · 第{pno}页",
                        "stem_md": "（请查看题目截图）",
                        "stem_image": f"problems/{prefix}/{out_img.name}",
                        "image_abs": out_img,
                    }
                )
            else:
                parts = [seg.strip() for seg in _Q_SPLIT_RE.split(text) if seg.strip() and len(seg.strip()) >= 10]
                if not parts:
                    parts = [text]
                for idx, seg in enumerate(parts, start=1):
                    items.append(
                        {
                            "id": f"{prefix}-p{pno:03d}-{idx:02d}",
                            "source": f"{prefix} · 第{pno}页 #{idx}",
                            "stem_md": seg[:1500],
                            "stem_image": None,
                            "image_abs": None,
                        }
                    )
            if len(items) >= max_items:
                break
    return items[:max_items]


async def _tag_problem_item(
    raw_item: dict[str, Any],
    default_node_id: str,
    *,
    auto_tag: bool,
) -> dict[str, Any]:
    existing_nodes = list_nodes()
    node_map = {n["id"]: n for n in FIXED_NODES}
    for n in existing_nodes:
        node_map.setdefault(n["id"], n)
    fallback_node = node_map.get(default_node_id) or FIXED_NODES[0]
    record: dict[str, Any] = {
        "id": raw_item["id"],
        "source": raw_item["source"],
        "node_id": fallback_node["id"],
        "prereq_tags": list(fallback_node.get("prereq_tags") or []),
        "note_ids": list(fallback_node.get("note_ids") or []),
        "stem_md": raw_item["stem_md"],
        "stem_image": raw_item.get("stem_image"),
        "official_solution_md": "（待补全老师原版解析，可结合题干由 AI 核验生成）",
    }

    if not auto_tag:
        return record

    class TagResult(BaseModel):
        node_id: str
        node_name: str = ""
        chapter_id: str = "ch-ext"
        chapter_label: str = "专题拓展"
        prereq_tags: list[str] = Field(default_factory=list)
        note_ids: list[str] = Field(default_factory=list)
        stem_md: str = ""
        official_solution_md: str = ""

    existing_nodes = list_nodes()
    existing_node_map = {n["id"]: n for n in existing_nodes}
    valid_notes = set(load_all_notes().keys())
    sys_prompt = build_bridge_tagger_prompt(existing_nodes or FIXED_NODES, list(load_all_notes().values()))
    img_abs = raw_item.get("image_abs")
    if img_abs and Path(img_abs).exists():
        data_url = encode_image_to_data_url(Path(img_abs))
        user_content: str | list[dict[str, Any]] = [
            {"type": "text", "text": f"原题文本：{raw_item['stem_md']}\n请识别图中题目并完成归类、前置标签标注与完整解答。"},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    else:
        user_content = f"原题文本：{raw_item['stem_md']}"

    res: TagResult = await llm_client.chat_json(
        [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_content},
        ],
        validator=TagResult,
        retries=1,
        temperature=0.1,
        max_tokens=1400,
    )
    if res.node_id in existing_node_map:
        record["node_id"] = res.node_id
    elif res.node_name.strip():
        created = ensure_knowledge_node(
            res.node_id,
            res.node_name.strip(),
            chapter_id=res.chapter_id or "ch-ext",
            chapter_label=res.chapter_label or "专题拓展",
            note_ids=[nid for nid in res.note_ids if nid in valid_notes],
            prereq_tags=[t.strip() for t in res.prereq_tags if t.strip()],
        )
        record["node_id"] = created["id"]
        record["node_name"] = created["name"]
        record["chapter_id"] = created["chapter_id"]
        record["chapter_label"] = created["chapter_label"]
    if res.prereq_tags:
        record["prereq_tags"] = [t.strip() for t in res.prereq_tags if t.strip()]
    if res.note_ids:
        filtered = [nid for nid in res.note_ids if nid in valid_notes]
        if filtered:
            record["note_ids"] = filtered
    if res.stem_md.strip():
        record["stem_md"] = res.stem_md.strip()
    if res.official_solution_md.strip():
        record["official_solution_md"] = res.official_solution_md.strip()
    return record


async def import_problem_set_material(
    filename: str,
    content_bytes: bytes,
    *,
    default_node_id: str = "limit-taylor",
    auto_tag: bool = True,
    pdf_mode: str = "auto",
) -> dict[str, Any]:
    """
    导入套题 / 习题册（作为出题源资料入库 SQLite problems 表）。
    支持 .jsonl / .zip（家教 scan_bundle_v1 包）/ .pdf。
    """
    if not content_bytes:
        raise ValueError("上传文件内容为空")

    valid_nodes = {n["id"] for n in FIXED_NODES} | {n["id"] for n in list_nodes()}
    if default_node_id not in valid_nodes:
        default_node_id = "limit-taylor"

    ext = Path(filename).suffix.lower()
    if ext not in (".jsonl", ".zip", ".pdf"):
        raise ValueError(f"套题/习题册仅支持 .pdf / .jsonl / .zip 格式，当前为: {ext or '未知'}")

    stem = _safe_stem(filename, "problem_set")
    out_jsonl_candidate = _unique_path(SETTINGS.imports_dir, f"user_{stem}", ".jsonl")
    prefix = out_jsonl_candidate.stem

    if ext == ".jsonl":
        out_jsonl = out_jsonl_candidate
        out_jsonl.parent.mkdir(parents=True, exist_ok=True)
        try:
            text = content_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content_bytes.decode("gb18030", errors="replace")
        out_jsonl.write_text(text.strip() + "\n", encoding="utf-8")
        ensure_schema()
        seed_fixed_nodes()
        count = import_jsonl(out_jsonl)
        sample_ids = []
        for raw in text.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                sample_ids.append(json.loads(raw).get("id"))
            except Exception:
                pass
            if len(sample_ids) >= 5:
                break
        return {
            "saved_file": f"data/imports/{out_jsonl.name}",
            "problems_imported": count,
            "sample_ids": [x for x in sample_ids if x],
        }

    if ext == ".zip":
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp.write(content_bytes)
            tmp_zip = Path(tmp.name)
        try:
            res = await convert_bundle_to_jsonl_async(
                tmp_zip,
                prefix=prefix,
                default_node_id=default_node_id,
                auto_tag=auto_tag,
                import_to_db=True,
                out_jsonl=out_jsonl_candidate,
            )
        finally:
            tmp_zip.unlink(missing_ok=True)
        return {
            "saved_file": res["out_jsonl"],
            "problems_imported": res["imported_count"],
            "copied_images": res["copied_images"],
            "sample_ids": [],
        }

    # .pdf 模式
    warning_msg = ""
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(content_bytes)
        tmp_pdf = Path(tmp.name)
    try:
        if pdf_mode == "scan":
            if SETTINGS.jiajiao_dir.exists():
                res = await ingest_pdf_via_jiajiao_async(
                    tmp_pdf,
                    prefix=prefix,
                    mode="scan",
                    default_node_id=default_node_id,
                    auto_tag=auto_tag,
                    import_to_db=True,
                )
                return {
                    "saved_file": res["out_jsonl"],
                    "problems_imported": res["imported_count"],
                    "copied_images": res["copied_images"],
                    "sample_ids": [],
                }
            warning_msg = "未检测到本机桌面「家教」切题目录，已自动切换为内置 PDF 切题模式。"

        raw_items = await asyncio.to_thread(
            _split_native_pdf_into_items, tmp_pdf, prefix=prefix, max_items=20 if auto_tag else 60
        )
    finally:
        tmp_pdf.unlink(missing_ok=True)

    if not raw_items:
        raise ValueError("未能从该 PDF 中切分出任何题目")

    ensure_schema()
    seed_fixed_nodes()
    sem = asyncio.Semaphore(4)

    async def _run_tag(item: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            try:
                return await _tag_problem_item(item, default_node_id, auto_tag=auto_tag)
            except Exception as err:
                print(f"[WARN] 单题自动标注失败 ({item['id']}): {err}")
                return await _tag_problem_item(item, default_node_id, auto_tag=False)

    records = await asyncio.gather(*(_run_tag(it) for it in raw_items))
    for rec in records:
        insert_problem(rec, preserve_cache=True)

    out_jsonl = out_jsonl_candidate
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    out_jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    out: dict[str, Any] = {
        "saved_file": f"data/imports/{out_jsonl.name}",
        "problems_imported": len(records),
        "sample_ids": [r["id"] for r in records[:5]],
    }
    if warning_msg:
        out["warning"] = warning_msg
    return out
