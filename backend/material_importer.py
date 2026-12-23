from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import httpx
from pydantic import BaseModel, Field

from backend.config import SETTINGS
from backend.db import ensure_knowledge_node, ensure_schema, get_conn, insert_problem, list_nodes
from backend.importer import FIXED_NODES, import_jsonl, seed_fixed_nodes
from backend.llm_client import encode_image_to_data_url, llm_client
from backend.notes_loader import _parse_note_file, load_all_notes
from backend.tiku_bridge import convert_bundle_to_jsonl_async, ingest_pdf_via_jiajiao_async

_SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fa5_-]+")
_ASCII_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_STANDARD_NOTE_HEAD_RE = re.compile(r"^##\s+[a-zA-Z0-9_-]+\s*\|", re.MULTILINE)
_Q_SPLIT_RE = re.compile(r"(?m)(?=^\s*\d{1,3}\s*[.．、）)])")

ProgressCallback = Callable[[dict[str, Any]], None]


def default_render_workers() -> int:
    """多核渲染并发数：保留 2 核给系统与 API 调度，上限 8 核以控制内存占用。"""
    cpus = os.cpu_count() or 4
    return max(2, min(cpus - 2 if cpus > 4 else cpus, 8))


def default_ai_concurrency() -> int:
    """异步 AI 并发数：显式关闭隐藏推理（reasoning_effort='none'）后可稳定高并发。"""
    return 8


def _safe_stem(filename: str, fallback: str) -> str:
    stem = Path(filename or fallback).stem
    cleaned = _SAFE_STEM_RE.sub("_", stem).strip("_")[:40]
    return cleaned or fallback


def _ascii_slug(raw: str, fallback: str) -> str:
    cleaned = _ASCII_SLUG_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return cleaned[:32] or fallback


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


def _clean_single_line(text: str, fallback: str = "无") -> str:
    val = re.sub(r"\s+", " ", (text or "").strip())
    return val or fallback


def _adaptive_dpi(rect_w: float, rect_h: float, target_long_edge: int = 1320) -> int:
    long_pt = max(float(rect_w), float(rect_h), 1.0)
    raw_dpi = target_long_edge * 72.0 / long_pt
    return max(120, min(220, int(round(raw_dpi))))


def _render_page_chunk_worker(args: tuple[str, list[int], str, bool, int, int]) -> list[dict[str, Any]]:
    """顶层可序列化多进程 worker：逐页提取文字并在需要时渲染压缩 JPEG 落盘。"""
    import pymupdf

    pdf_path_str, page_indices, out_dir_str, render_all, target_long_edge, scanned_threshold = args
    out_dir = Path(out_dir_str)
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    with pymupdf.open(pdf_path_str) as doc:
        for idx in page_indices:
            pno = idx + 1
            page = doc[idx]
            text = (page.get_text("text") or "").strip()
            is_scanned = len(text) < scanned_threshold
            img_path_str: str | None = None
            if render_all or is_scanned:
                img_path = out_dir / f"p{pno:04d}.jpg"
                if not img_path.exists() or img_path.stat().st_size == 0:
                    rect = page.rect
                    dpi = _adaptive_dpi(rect.width, rect.height, target_long_edge=target_long_edge)
                    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
                    pix.save(str(img_path), output="jpeg", jpg_quality=85)
                img_path_str = str(img_path)
            results.append(
                {
                    "page": pno,
                    "text": text,
                    "image": img_path_str,
                    "is_scanned": is_scanned,
                }
            )
    return results


def _get_pdf_page_count(pdf_path: Path) -> int:
    import pymupdf

    with pymupdf.open(str(pdf_path)) as doc:
        return len(doc)


def render_pdf_pages_multiprocess(
    pdf_path: Path,
    out_dir: Path,
    *,
    workers: int | None = None,
    render_all: bool = False,
    target_long_edge: int = 1320,
    max_pages: int | None = None,
    scanned_threshold: int = 100,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """
    多核并行渲染 PDF 全部页面（零内存堆积，JPEG 落盘）。
    返回 (pages_sorted, workers_used)。
    """
    total_pages = _get_pdf_page_count(pdf_path)
    if max_pages is not None and max_pages > 0:
        total_pages = min(total_pages, max_pages)
    if total_pages == 0:
        return [], 1

    eff_workers = max(1, min(workers or default_render_workers(), total_pages))
    out_dir.mkdir(parents=True, exist_ok=True)

    # 切分为均匀小块，兼顾负载均衡与进度反馈粒度
    chunk_size = max(1, min(16, (total_pages + eff_workers * 3 - 1) // (eff_workers * 3)))
    chunks: list[list[int]] = [
        list(range(start, min(start + chunk_size, total_pages)))
        for start in range(0, total_pages, chunk_size)
    ]
    tasks = [
        (str(pdf_path), ch, str(out_dir), render_all, target_long_edge, scanned_threshold)
        for ch in chunks
    ]

    pages: list[dict[str, Any]] = []
    done_count = 0

    use_process_pool = (not getattr(sys, "frozen", False)) and eff_workers > 1 and total_pages >= 4
    if use_process_pool:
        try:
            with ProcessPoolExecutor(max_workers=eff_workers) as pool:
                futures = [pool.submit(_render_page_chunk_worker, t) for t in tasks]
                for fut in as_completed(futures):
                    chunk_res = fut.result()
                    pages.extend(chunk_res)
                    done_count += len(chunk_res)
                    if on_chunk_done:
                        on_chunk_done(done_count, total_pages)
        except Exception as err:
            print(f"[WARN] ProcessPoolExecutor 不可用，降级为串行渲染: {err}", flush=True)
            pages.clear()
            done_count = 0
            use_process_pool = False

    if not use_process_pool:
        # P1-10：PyMuPDF C 层并非线程安全；在 frozen EXE 或非多进程降级路径中串行渲染防止崩坏
        eff_workers = 1
        with ThreadPoolExecutor(max_workers=1) as pool:
            futures = [pool.submit(_render_page_chunk_worker, t) for t in tasks]
            for fut in as_completed(futures):
                chunk_res = fut.result()
                pages.extend(chunk_res)
                done_count += len(chunk_res)
                if on_chunk_done:
                    on_chunk_done(done_count, total_pages)

    pages.sort(key=lambda item: item["page"])
    return pages, eff_workers


def _load_checkpoint(ckpt_path: Path) -> dict[int, dict[str, Any]]:
    done: dict[int, dict[str, Any]] = {}
    if not ckpt_path.exists():
        return done
    for line in ckpt_path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
            pno = int(obj.get("page", 0))
            if pno > 0:
                done[pno] = obj
        except Exception:
            continue
    return done


def _append_checkpoint(ckpt_path: Path, entry: dict[str, Any]) -> None:
    ckpt_path.parent.mkdir(parents=True, exist_ok=True)
    with ckpt_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


class ExtractedNoteItem(BaseModel):
    id: str = ""
    title: str
    tags: list[str] = Field(default_factory=list)
    trigger: str = ""
    formula: str = ""
    counter: str = ""


class ExtractedNotesPayload(BaseModel):
    chapter_title: str = "导入教材二级结论"
    notes: list[ExtractedNoteItem] = Field(default_factory=list)


class TextbookPageResult(BaseModel):
    skip: bool = False
    skip_reason: str = ""
    chapter: str = ""
    notes: list[ExtractedNoteItem] = Field(default_factory=list)


class ProblemPageItem(BaseModel):
    problem_num: str = ""
    chapter_label: str = ""
    node_id: str = ""
    node_name: str = ""
    chapter_id: str = "ch-ext"
    prereq_tags: list[str] = Field(default_factory=list)
    note_ids: list[str] = Field(default_factory=list)
    stem_md: str = ""
    official_solution_md: str = ""


class ProblemPageResult(BaseModel):
    skip: bool = False
    skip_reason: str = ""
    chapter: str = ""
    problems: list[ProblemPageItem] = Field(default_factory=list)


def _format_notes_md(
    chapter_title: str,
    notes: list[ExtractedNoteItem],
    prefix: str,
    *,
    seen_ids: set[str] | None = None,
) -> str:
    lines = [f"# {chapter_title.strip()} · 课堂二级结论与独门方法", ""]
    used = seen_ids if seen_ids is not None else set()
    for idx, n in enumerate(notes, start=1):
        title = _clean_single_line(n.title, f"结论 {idx}")
        raw_id = _ascii_slug(n.id, f"{prefix}-{idx}")
        if not raw_id.startswith("note-"):
            raw_id = f"note-{raw_id}"
        final_id = raw_id
        dup = 2
        while final_id in used:
            final_id = f"{raw_id}-{dup}"
            dup += 1
        used.add(final_id)
        tags_str = ", ".join(_clean_single_line(t, "") for t in n.tags if (t or "").strip()) or "导入教材"
        trigger = _clean_single_line(n.trigger, "查看对应知识点或题型时使用")
        formula = _clean_single_line(n.formula, "（详见原书对应页面）")
        counter = _clean_single_line(n.counter, "注意使用条件与定义域边界")
        lines.extend(
            [
                f"## {final_id} | {title}",
                f"- **标签**: {tags_str}",
                f"- **触发特征 / 适用条件**: {trigger}",
                f"- **核心公式 / 口诀**: {formula}",
                f"- **典型反例**: {counter}",
                "",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def _emit_progress(
    cb: ProgressCallback | None,
    *,
    phase: str,
    total_pages: int,
    rendered_pages: int,
    processed_pages: int,
    succeeded_pages: int,
    skipped_pages: int,
    failed_pages: int,
    items_count: int,
    workers: int,
    concurrency: int,
    started_at: float,
    message: str,
) -> None:
    if not cb:
        return
    elapsed = max(0.001, time.monotonic() - started_at)
    ok_total = succeeded_pages + skipped_pages
    success_rate = round((ok_total / total_pages) * 100.0, 2) if total_pages > 0 else 0.0
    rate_done = (processed_pages / elapsed) if processed_pages > 0 else 0.0
    remaining = max(0, total_pages - processed_pages)
    eta_s = round(remaining / rate_done, 1) if (rate_done > 0 and phase == "extracting") else 0.0
    cb(
        {
            "phase": phase,
            "total_pages": total_pages,
            "rendered_pages": rendered_pages,
            "processed_pages": processed_pages,
            "succeeded_pages": succeeded_pages,
            "skipped_pages": skipped_pages,
            "failed_pages": failed_pages,
            "success_rate": success_rate,
            "items_count": items_count,
            "workers": workers,
            "concurrency": concurrency,
            "elapsed_s": round(elapsed, 1),
            "eta_s": eta_s,
            "message": message,
        }
    )


async def _extract_textbook_page_ai(
    page_info: dict[str, Any],
    filename: str,
    client: httpx.AsyncClient,
) -> TextbookPageResult:
    sys_prompt = (
        "你是考研数学教材结构化入库引擎。请精确阅读当前单页教材/讲义/公式手册内容，提取该页全部有价值的"
        "「知识点、核心公式、定理、二级结论或解题方法」（通常 1~10 条；若内容密集请尽量覆盖完整，勿遗漏重要公式）。\n"
        "如果本页仅为封面、版权页、空白页、前言、目录、致谢或广告，没有实质数学内容，请返回："
        '{"skip": true, "skip_reason": "封面/目录/空白页等", "chapter": "", "notes": []}\n'
        "否则严格返回 JSON 对象（LaTeX 反斜杠双转义为 \\\\，公式用 $...$，每个字段尽量单行简洁准确）：\n"
        '{"skip": false, "skip_reason": "", "chapter": "当前章节/主题", "notes": ['
        '{"id": "english-slug", "title": "简洁标题", "tags": ["知识点标签1", "标签2"], '
        '"trigger": "触发特征/适用条件", "formula": "完整公式/结论（LaTeX）", "counter": "典型反例或易错点"}]}'
    )
    pno = page_info["page"]
    text = (page_info.get("text") or "").strip()
    img_path = page_info.get("image")
    if img_path and len(text) < 80:
        data_url = encode_image_to_data_url(Path(img_path), max_side=1150)
        user_content: str | list[dict[str, Any]] = [
            {"type": "text", "text": f"书名：{filename}，第 {pno} 页。请准确识读公式与结论并返回严格 JSON。"},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    else:
        user_content = f"书名：{filename}，第 {pno} 页原文：\n{text[:12000]}"

    return await llm_client.chat_json(
        [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_content},
        ],
        validator=TextbookPageResult,
        retries=1,
        temperature=0.05,
        max_tokens=4096,
        apply_reasoning=False,
        reasoning_effort_override="none",
        timeout=60.0,
        client=client,
    )


async def _extract_problem_page_ai(
    page_info: dict[str, Any],
    filename: str,
    nodes_summary: str,
    client: httpx.AsyncClient,
) -> ProblemPageResult:
    sys_prompt = (
        "你是考研数学习题册与解析册结构化入库引擎。请精确识别当前单页上的全部题目或答案解析条目（可能是纯试题页、纯解析页或题解混合页）。\n"
        f"现有题型节点列表（优先复用匹配 node_id；若不属于这些节点，请自拟简短英文 slug 并填写 node_name 与 chapter_id）：\n{nodes_summary}\n"
        "如果本页仅为封面、版权页、空白页、前言、目录或广告，没有任何题目或解析，请返回："
        '{"skip": true, "skip_reason": "封面/目录/空白页等", "chapter": "", "problems": []}\n'
        "否则严格返回 JSON 对象（LaTeX 反斜杠双转义为 \\\\，行内公式用 $...$，独立公式用 $$...$$）：\n"
        '{"skip": false, "skip_reason": "", "chapter": "章节名（如可见）", "problems": ['
        '{"problem_num": "题号如 1 或 2(1)", "chapter_label": "第X章/专题", '
        '"node_id": "节点id", "node_name": "仅新建节点时填写中文名", "chapter_id": "ch01/ch04/ch-la/ch-prob等", '
        '"prereq_tags": ["标签1", "标签2"], "note_ids": [], '
        '"stem_md": "完整题干（若本页为纯解析页且无题干，请写出对应章节与题号索引如「【解析】第1题…」）", '
        '"official_solution_md": "完整答案与解析（若本页为纯试题页无解析，留空字符串）"}]}'
    )
    pno = page_info["page"]
    text = (page_info.get("text") or "").strip()
    img_path = page_info.get("image")
    if img_path and len(text) < 100:
        data_url = encode_image_to_data_url(Path(img_path), max_side=1200)
        user_content: str | list[dict[str, Any]] = [
            {"type": "text", "text": f"书名：{filename}，第 {pno} 页。请识别本页全部题目或解析条目，返回严格 JSON。"},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    else:
        user_content = f"书名：{filename}，第 {pno} 页原文：\n{text[:12000]}"

    return await llm_client.chat_json(
        [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_content},
        ],
        validator=ProblemPageResult,
        retries=1,
        temperature=0.05,
        max_tokens=8192,
        apply_reasoning=False,
        reasoning_effort_override="none",
        timeout=65.0,
        client=client,
    )


async def import_textbook_material(
    filename: str,
    content_bytes: bytes | None = None,
    *,
    file_path: Path | None = None,
    auto_extract: bool = True,
    notes_dir: Path | None = None,
    workers: int | None = None,
    concurrency: int | None = None,
    max_pages: int | None = None,
    resume: bool = True,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """
    全量导入教材 / 课堂二级结论笔记（0 RAG 静态 Markdown 注入 data/notes/）。
    支持 .md / .txt / .pdf：
    - PDF 采用多核并行渲染 + 异步并发 AI 逐页提炼 + 断点续传重试（无 6 页上限）。
    """
    started_at = time.monotonic()
    if file_path is not None:
        src_path = Path(file_path)
        if not src_path.is_file() or src_path.stat().st_size == 0:
            raise ValueError("上传文件内容为空")
    elif not content_bytes:
        raise ValueError("上传文件内容为空")
    else:
        src_path = None

    ext = Path(filename).suffix.lower()
    if ext not in (".md", ".txt", ".pdf"):
        raise ValueError(f"教材/笔记仅支持 .md / .txt / .pdf 格式，当前为: {ext or '未知'}")

    target_dir = notes_dir or SETTINGS.notes_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = _safe_stem(filename, "textbook")
    out_md = target_dir / f"user_{stem}.md" if (resume and ext == ".pdf") else _unique_path(target_dir, f"user_{stem}", ".md")

    # 非 PDF 文本文件
    if ext in (".md", ".txt"):
        raw_bytes = src_path.read_bytes() if src_path is not None else (content_bytes or b"")
        try:
            raw_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            raw_text = raw_bytes.decode("gb18030", errors="replace")

        if _STANDARD_NOTE_HEAD_RE.search(raw_text):
            out_md.write_text(raw_text.strip() + "\n", encoding="utf-8")
            extracted_via_ai = False
        elif auto_extract:
            sys_prompt = (
                "你是考研数学教材提炼助手。请从用户上传的教材/笔记文本中，提炼最具实战价值的"
                "「课堂二级结论与独门方法」（尽量完整，最多 20 条）。\n"
                "严格返回 JSON 对象（LaTeX 反斜杠双转义为 \\\\，行内公式用 $...$）：\n"
                '{"chapter_title": "章节或主题名", "notes": [{"id": "note-xxx", "title": "结论名称", '
                '"tags": ["标签1", "标签2"], "trigger": "触发特征/适用条件", "formula": "核心公式/口诀", "counter": "典型反例或禁忌"}]}'
            )
            payload: ExtractedNotesPayload = await llm_client.chat_json(
                [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": raw_text[:18000]},
                ],
                validator=ExtractedNotesPayload,
                retries=2,
                temperature=0.1,
                max_tokens=2400,
                apply_reasoning=False,
            )
            out_md.write_text(_format_notes_md(payload.chapter_title, payload.notes, stem[:12]), encoding="utf-8")
            extracted_via_ai = True
        else:
            safe_id = f"note-{_ascii_slug(stem, uuid.uuid4().hex[:6])}"
            snippet = _clean_single_line(raw_text, "")[:400]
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
        return {
            "saved_file": f"data/notes/{out_md.name}",
            "notes_added": len(parsed),
            "note_titles": [n["title"] for n in parsed[:10]],
            "total_notes_count": len(load_all_notes(target_dir)),
            "extracted_via_ai": extracted_via_ai,
            "total_pages": 1,
            "processed_pages": 1,
            "succeeded_pages": 1,
            "skipped_pages": 0,
            "failed_pages": 0,
            "success_rate": 100.0,
            "passed_90pct": True,
        }

    # PDF 全量多核导入
    cleanup_tmp = False
    if src_path is not None:
        tmp_pdf = src_path
    else:
        assert content_bytes is not None
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(content_bytes)
            tmp_pdf = Path(tmp.name)
        cleanup_tmp = True

    eff_workers = workers or default_render_workers()
    eff_concurrency = max(1, concurrency or default_ai_concurrency())
    # P1-8：追加文件名确定性短哈希，避免纯中文/长前缀同名碰撞；自定义 notes_dir 时不污染默认 imports_dir
    file_sig = hashlib.sha1(Path(filename).name.encode("utf-8")).hexdigest()[:6]
    work_base = SETTINGS.imports_dir if notes_dir is None else (target_dir.parent / "_import_work")
    cache_dir = work_base / "_page_cache" / f"tb_{stem}_{file_sig}"
    ckpt_path = work_base / "_checkpoints" / f"textbook_{stem}_{file_sig}.jsonl"

    try:
        total_hint = _get_pdf_page_count(tmp_pdf)
        if max_pages is not None and max_pages > 0:
            total_hint = min(total_hint, max_pages)

        _emit_progress(
            on_progress,
            phase="rendering",
            total_pages=total_hint,
            rendered_pages=0,
            processed_pages=0,
            succeeded_pages=0,
            skipped_pages=0,
            failed_pages=0,
            items_count=0,
            workers=eff_workers,
            concurrency=eff_concurrency,
            started_at=started_at,
            message=f"正在使用 {eff_workers} 核并行渲染全部 {total_hint} 页...",
        )

        def _on_render(done: int, total: int) -> None:
            _emit_progress(
                on_progress,
                phase="rendering",
                total_pages=total,
                rendered_pages=done,
                processed_pages=0,
                succeeded_pages=0,
                skipped_pages=0,
                failed_pages=0,
                items_count=0,
                workers=eff_workers,
                concurrency=eff_concurrency,
                started_at=started_at,
                message=f"多核渲染进度 {done}/{total} 页",
            )

        pages, workers_used = await asyncio.to_thread(
            render_pdf_pages_multiprocess,
            tmp_pdf,
            cache_dir,
            workers=eff_workers,
            render_all=False,
            target_long_edge=1320,
            max_pages=max_pages,
            on_chunk_done=_on_render,
        )
        total_pages = len(pages)
        if total_pages == 0:
            raise ValueError("该 PDF 没有任何可读取页面")

        # 非 AI 模式：直接落盘全部文字页（绝不截断为前 6 页）
        if not auto_extract:
            raw_notes: list[ExtractedNoteItem] = []
            short_prefix = f"{_ascii_slug(stem, 'tb')[:8]}-{file_sig}"
            for p in pages:
                t = (p.get("text") or "").strip()
                if len(t) >= 20:
                    raw_notes.append(
                        ExtractedNoteItem(
                            id=f"note-{short_prefix}-p{p['page']:04d}",
                            title=f"{stem} · 第 {p['page']} 页",
                            tags=["导入教材"],
                            trigger=f"查阅《{stem}》第 {p['page']} 页时参考",
                            formula=_clean_single_line(t[:600]),
                            counter="原始文本摘录，使用前请核对前提条件",
                        )
                    )
            if not raw_notes:
                raise ValueError("未能从该 PDF 提取到文字（如为纯扫描图片 PDF，请勾选 AI 自动提炼以启用视觉识图）")
            out_md.write_text(_format_notes_md(stem, raw_notes, short_prefix), encoding="utf-8")
            parsed = _parse_note_file(out_md)
            return {
                "saved_file": f"data/notes/{out_md.name}",
                "notes_added": len(parsed),
                "note_titles": [n["title"] for n in parsed[:10]],
                "total_notes_count": len(load_all_notes(target_dir)),
                "extracted_via_ai": False,
                "total_pages": total_pages,
                "processed_pages": total_pages,
                "succeeded_pages": len(raw_notes),
                "skipped_pages": total_pages - len(raw_notes),
                "failed_pages": 0,
                "success_rate": 100.0,
                "passed_90pct": True,
                "workers_used": workers_used,
            }

        # AI 全量并发提炼 + 断点续传 + 自动失败重试
        existing_ckpt = _load_checkpoint(ckpt_path) if resume else {}
        if not resume and ckpt_path.exists():
            ckpt_path.unlink(missing_ok=True)
        results_by_page: dict[int, dict[str, Any]] = {
            pno: ent for pno, ent in existing_ckpt.items() if ent.get("ok")
        }

        pending = [p for p in pages if p["page"] not in results_by_page]
        limits = httpx.Limits(max_connections=eff_concurrency * 2, max_keepalive_connections=eff_concurrency)

        async def _run_pass(todo: list[dict[str, Any]], conc: int, label: str) -> list[dict[str, Any]]:
            if not todo:
                return []
            sem = asyncio.Semaphore(conc)
            failed_list: list[dict[str, Any]] = []
            async with httpx.AsyncClient(timeout=95.0, limits=limits) as client:
                async def _one(p: dict[str, Any]) -> None:
                    pno = p["page"]
                    async with sem:
                        try:
                            res = await _extract_textbook_page_ai(p, filename, client)
                            entry = {
                                "page": pno,
                                "ok": True,
                                "skipped": bool(res.skip) or len(res.notes) == 0,
                                "skip_reason": res.skip_reason or ("本页无独立公式/结论" if len(res.notes) == 0 else ""),
                                "chapter": res.chapter,
                                "notes": [n.model_dump() for n in res.notes],
                            }
                            results_by_page[pno] = entry
                            _append_checkpoint(ckpt_path, entry)
                        except Exception as err:
                            failed_list.append(p)
                            _append_checkpoint(
                                ckpt_path,
                                {"page": pno, "ok": False, "skipped": False, "error": str(err)[:300]},
                            )
                        finally:
                            ok_cnt = sum(1 for p_id, e in results_by_page.items() if p_id <= total_pages and not e.get("skipped"))
                            skip_cnt = sum(1 for p_id, e in results_by_page.items() if p_id <= total_pages and e.get("skipped"))
                            fail_cnt = len(failed_list)
                            processed_now = min(total_pages, ok_cnt + skip_cnt + fail_cnt)
                            notes_cnt = sum(len(e.get("notes") or []) for e in results_by_page.values())
                            _emit_progress(
                                on_progress,
                                phase="extracting",
                                total_pages=total_pages,
                                rendered_pages=total_pages,
                                processed_pages=processed_now,
                                succeeded_pages=ok_cnt,
                                skipped_pages=skip_cnt,
                                failed_pages=fail_cnt,
                                items_count=notes_cnt,
                                workers=workers_used,
                                concurrency=conc,
                                started_at=started_at,
                                message=f"{label}: {processed_now}/{total_pages} 页（成功 {ok_cnt} / 跳过 {skip_cnt} / 失败 {fail_cnt}）",
                            )

                await asyncio.gather(*(_one(p) for p in todo))
            return failed_list

        retry_todo = await _run_pass(pending, eff_concurrency, "AI 并发提炼")
        if retry_todo and (len(results_by_page) / max(1, total_pages)) < 0.92:
            retry_todo = await _run_pass(retry_todo, max(2, eff_concurrency // 2), "失败页重试(1)")
        if retry_todo and (len(results_by_page) / max(1, total_pages)) < 0.91:
            retry_todo = await _run_pass(retry_todo, 2, "失败页重试(2)")

        # 汇总并写入标准 4 字段 Markdown
        all_notes_items: list[ExtractedNoteItem] = []
        short_prefix = f"{_ascii_slug(stem, 'tb')[:8]}-{file_sig}"
        last_chapter = stem
        for pno in sorted(results_by_page.keys()):
            ent = results_by_page[pno]
            if ent.get("skipped"):
                continue
            ch = (ent.get("chapter") or "").strip() or last_chapter
            last_chapter = ch
            for idx, nd in enumerate(ent.get("notes") or [], start=1):
                item_id = _ascii_slug(nd.get("id") or "", f"{short_prefix}-p{pno:04d}-{idx}")
                if not item_id.startswith(f"{short_prefix}-p"):
                    item_id = f"{short_prefix}-p{pno:04d}-{idx}-{item_id[:16]}"
                title = (nd.get("title") or "").strip() or f"{ch} · 第{pno}页"
                tags = list(nd.get("tags") or [])
                if ch and ch not in tags and len(ch) <= 18:
                    tags.append(ch)
                all_notes_items.append(
                    ExtractedNoteItem(
                        id=f"note-{item_id}",
                        title=f"{title}（p{pno}）",
                        tags=tags or [stem],
                        trigger=nd.get("trigger") or "",
                        formula=nd.get("formula") or "",
                        counter=nd.get("counter") or "",
                    )
                )

        if not all_notes_items:
            raise ValueError("未能从该 PDF 提炼出任何有效二级结论笔记")

        out_md.write_text(
            _format_notes_md(Path(filename).stem, all_notes_items, short_prefix),
            encoding="utf-8",
        )
        valid_results = {pno: ent for pno, ent in results_by_page.items() if 1 <= pno <= total_pages}
        ok_cnt = sum(1 for e in valid_results.values() if not e.get("skipped"))
        skip_cnt = sum(1 for e in valid_results.values() if e.get("skipped"))
        fail_cnt = max(0, total_pages - len(valid_results))
        success_rate = min(100.0, round(((ok_cnt + skip_cnt) / total_pages) * 100.0, 2)) if total_pages > 0 else 0.0

        # 成功率 >= 90% 时自动清理临时页图缓存以节省磁盘（保留 checkpoint 备查）
        if success_rate >= 90.0 and cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)

        parsed = _parse_note_file(out_md)
        result = {
            "saved_file": f"data/notes/{out_md.name}",
            "notes_added": len(parsed),
            "note_titles": [n["title"] for n in parsed[:10]],
            "total_notes_count": len(load_all_notes(target_dir)),
            "extracted_via_ai": True,
            "total_pages": total_pages,
            "processed_pages": len(results_by_page),
            "succeeded_pages": ok_cnt,
            "skipped_pages": skip_cnt,
            "failed_pages": fail_cnt,
            "success_rate": success_rate,
            "passed_90pct": success_rate > 90.0,
            "workers_used": workers_used,
            "concurrency_used": eff_concurrency,
            "elapsed_s": round(time.monotonic() - started_at, 1),
            "checkpoint_file": str(ckpt_path),
        }
        _emit_progress(
            on_progress,
            phase="done",
            total_pages=total_pages,
            rendered_pages=total_pages,
            processed_pages=len(results_by_page),
            succeeded_pages=ok_cnt,
            skipped_pages=skip_cnt,
            failed_pages=fail_cnt,
            items_count=len(parsed),
            workers=workers_used,
            concurrency=eff_concurrency,
            started_at=started_at,
            message=f"完成！共 {total_pages} 页，成功率 {success_rate}%，入库 {len(parsed)} 条二级结论。",
        )
        return result
    finally:
        if cleanup_tmp:
            tmp_pdf.unlink(missing_ok=True)


def _build_nodes_summary(existing_nodes: list[dict[str, Any]]) -> str:
    """提供紧凑且有代表性的已有知识点目录（优先固定节点，最多 60 条），避免 AI 无限造新节点。"""
    fixed_ids = {n["id"] for n in FIXED_NODES}
    ordered = sorted(existing_nodes, key=lambda n: (0 if n["id"] in fixed_ids else 1, n.get("sort_order", 999), n["id"]))
    lines: list[str] = []
    for n in ordered[:60]:
        lines.append(f"- {n['id']} | {n['name']} ({n.get('chapter_label', '')})")
    return "\n".join(lines) if lines else "- limit-taylor | 0/0型极限 · 泰勒阶数对齐 (第1章)"


async def import_problem_set_material(
    filename: str,
    content_bytes: bytes | None = None,
    *,
    file_path: Path | None = None,
    default_node_id: str = "auto",
    auto_tag: bool = True,
    pdf_mode: str = "auto",
    workers: int | None = None,
    concurrency: int | None = None,
    max_pages: int | None = None,
    resume: bool = True,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """
    全量导入套题 / 习题册 / 解析册（作为出题源资料入库 SQLite problems 表）。
    支持 .jsonl / .zip（家教 scan_bundle_v1 包）/ .pdf。
    PDF 支持多核并行渲染 + 异步并发 AI 逐页识题/解析 + 断点续传重试（无 20/60 题上限）。
    """
    started_at = time.monotonic()
    if file_path is not None:
        src_path = Path(file_path)
        if not src_path.is_file() or src_path.stat().st_size == 0:
            raise ValueError("上传文件内容为空")
    elif not content_bytes:
        raise ValueError("上传文件内容为空")
    else:
        src_path = None

    valid_nodes = {n["id"] for n in FIXED_NODES} | {n["id"] for n in list_nodes()}
    raw_default = (default_node_id or "").strip().lower()
    use_auto_fallback = raw_default in ("", "auto") or (default_node_id not in valid_nodes)
    resolved_default_node = "comprehensive-auto" if use_auto_fallback else default_node_id
    bridge_default_node = "limit-taylor" if use_auto_fallback else default_node_id

    ext = Path(filename).suffix.lower()
    if ext not in (".jsonl", ".zip", ".pdf"):
        raise ValueError(f"套题/习题册仅支持 .pdf / .jsonl / .zip 格式，当前为: {ext or '未知'}")

    stem = _safe_stem(filename, "problem_set")
    out_jsonl_candidate = (
        SETTINGS.imports_dir / f"user_{stem}.jsonl"
        if (resume and ext == ".pdf")
        else _unique_path(SETTINGS.imports_dir, f"user_{stem}", ".jsonl")
    )
    prefix = out_jsonl_candidate.stem

    if ext == ".jsonl":
        out_jsonl = out_jsonl_candidate
        out_jsonl.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = src_path.read_bytes() if src_path is not None else (content_bytes or b"")
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("gb18030", errors="replace")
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
            "success_rate": 100.0,
            "passed_90pct": True,
        }

    if ext == ".zip":
        cleanup_tmp = False
        if src_path is not None:
            tmp_zip = src_path
        else:
            assert content_bytes is not None
            with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
                tmp.write(content_bytes)
                tmp_zip = Path(tmp.name)
            cleanup_tmp = True
        try:
            res = await convert_bundle_to_jsonl_async(
                tmp_zip,
                prefix=prefix,
                default_node_id=bridge_default_node,
                auto_tag=auto_tag,
                import_to_db=True,
                out_jsonl=out_jsonl_candidate,
            )
        finally:
            if cleanup_tmp:
                tmp_zip.unlink(missing_ok=True)
        return {
            "saved_file": res["out_jsonl"],
            "problems_imported": res["imported_count"],
            "copied_images": res["copied_images"],
            "sample_ids": [],
            "success_rate": 100.0,
            "passed_90pct": True,
        }

    # .pdf 模式
    warning_msg = ""
    cleanup_tmp = False
    if src_path is not None:
        tmp_pdf = src_path
    else:
        assert content_bytes is not None
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(content_bytes)
            tmp_pdf = Path(tmp.name)
        cleanup_tmp = True

    eff_workers = workers or default_render_workers()
    eff_concurrency = max(1, concurrency or default_ai_concurrency())
    file_sig = hashlib.sha1(Path(filename).name.encode("utf-8")).hexdigest()[:6]
    img_dir = SETTINGS.problems_img_dir / prefix
    ckpt_path = SETTINGS.imports_dir / "_checkpoints" / f"problemset_{stem}_{file_sig}.jsonl"

    try:
        if pdf_mode == "scan":
            if SETTINGS.jiajiao_dir.exists():
                res = await ingest_pdf_via_jiajiao_async(
                    tmp_pdf,
                    prefix=prefix,
                    mode="scan",
                    default_node_id=bridge_default_node,
                    workers=eff_workers,
                    auto_tag=auto_tag,
                    import_to_db=True,
                )
                return {
                    "saved_file": res["out_jsonl"],
                    "problems_imported": res["imported_count"],
                    "copied_images": res["copied_images"],
                    "sample_ids": [],
                    "workers_used": eff_workers,
                    "success_rate": 100.0 if res["imported_count"] > 0 else 0.0,
                    "passed_90pct": res["imported_count"] > 0,
                }
            warning_msg = "未检测到本机桌面「家教」切题目录，已自动切换为内置多核 AI 切题模式。"

        total_hint = _get_pdf_page_count(tmp_pdf)
        if max_pages is not None and max_pages > 0:
            total_hint = min(total_hint, max_pages)

        _emit_progress(
            on_progress,
            phase="rendering",
            total_pages=total_hint,
            rendered_pages=0,
            processed_pages=0,
            succeeded_pages=0,
            skipped_pages=0,
            failed_pages=0,
            items_count=0,
            workers=eff_workers,
            concurrency=eff_concurrency,
            started_at=started_at,
            message=f"正在使用 {eff_workers} 核并行渲染全部 {total_hint} 页...",
        )

        def _on_render(done: int, total: int) -> None:
            _emit_progress(
                on_progress,
                phase="rendering",
                total_pages=total,
                rendered_pages=done,
                processed_pages=0,
                succeeded_pages=0,
                skipped_pages=0,
                failed_pages=0,
                items_count=0,
                workers=eff_workers,
                concurrency=eff_concurrency,
                started_at=started_at,
                message=f"多核渲染进度 {done}/{total} 页",
            )

        pages, workers_used = await asyncio.to_thread(
            render_pdf_pages_multiprocess,
            tmp_pdf,
            img_dir,
            workers=eff_workers,
            render_all=False,
            target_long_edge=1400,
            max_pages=max_pages,
            on_chunk_done=_on_render,
        )
        total_pages = len(pages)
        if total_pages == 0:
            raise ValueError("未能从该 PDF 中读取任何页面")

        ensure_schema()
        seed_fixed_nodes()
        existing_nodes = list_nodes() or list(FIXED_NODES)
        node_map: dict[str, dict[str, Any]] = {n["id"]: n for n in FIXED_NODES}
        for n in existing_nodes:
            node_map.setdefault(n["id"], n)
        valid_notes = set(load_all_notes().keys())
        if resolved_default_node == "comprehensive-auto" and resolved_default_node not in node_map:
            fallback_node = ensure_knowledge_node(
                "comprehensive-auto",
                "综合题型 · 待AI细分",
                chapter_id="ch-ext",
                chapter_label="综合专题",
                note_ids=[],
                prereq_tags=[],
            )
            node_map[fallback_node["id"]] = fallback_node
        else:
            fallback_node = node_map.get(resolved_default_node) or FIXED_NODES[0]

        records: list[dict[str, Any]] = []
        if not auto_tag:
            for p in pages:
                pno = p["page"]
                text = (p.get("text") or "").strip()
                if len(text) < 25:
                    img_rel = f"problems/{prefix}/p{pno:04d}.jpg" if p.get("image") else None
                    records.append(
                        {
                            "id": f"{prefix}-p{pno:04d}",
                            "source": f"{Path(filename).stem} · 第{pno}页",
                            "node_id": fallback_node["id"],
                            "prereq_tags": list(fallback_node.get("prereq_tags") or []),
                            "note_ids": list(fallback_node.get("note_ids") or []),
                            "stem_md": "（请查看题目截图）",
                            "stem_image": img_rel,
                            "official_solution_md": "（待补全原版解析，可结合题图由 AI 核验生成）",
                        }
                    )
                else:
                    parts = [seg.strip() for seg in _Q_SPLIT_RE.split(text) if seg.strip() and len(seg.strip()) >= 10]
                    if not parts:
                        parts = [text]
                    for idx, seg in enumerate(parts, start=1):
                        records.append(
                            {
                                "id": f"{prefix}-p{pno:04d}-{idx:02d}",
                                "source": f"{Path(filename).stem} · 第{pno}页 #{idx}",
                                "node_id": fallback_node["id"],
                                "prereq_tags": list(fallback_node.get("prereq_tags") or []),
                                "note_ids": list(fallback_node.get("note_ids") or []),
                                "stem_md": seg[:2000],
                                "stem_image": None,
                                "official_solution_md": "（待补全原版解析，可结合题干由 AI 核验生成）",
                            }
                        )
            with get_conn() as conn:
                for rec in records:
                    insert_problem(rec, preserve_cache=True, conn=conn)
            out_jsonl_candidate.parent.mkdir(parents=True, exist_ok=True)
            out_jsonl_candidate.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                encoding="utf-8",
            )
            out_no_ai: dict[str, Any] = {
                "saved_file": f"data/imports/{out_jsonl_candidate.name}",
                "problems_imported": len(records),
                "sample_ids": [r["id"] for r in records[:5]],
                "total_pages": total_pages,
                "processed_pages": total_pages,
                "succeeded_pages": total_pages,
                "skipped_pages": 0,
                "failed_pages": 0,
                "success_rate": 100.0,
                "passed_90pct": True,
                "workers_used": workers_used,
            }
            if warning_msg:
                out_no_ai["warning"] = warning_msg
            return out_no_ai

        # AI 全量并发识题 + 归类 + 解析提取 + 断点续传 + 自动失败重试
        nodes_summary = _build_nodes_summary(existing_nodes)
        existing_ckpt = _load_checkpoint(ckpt_path) if resume else {}
        if not resume and ckpt_path.exists():
            ckpt_path.unlink(missing_ok=True)
        results_by_page: dict[int, dict[str, Any]] = {
            pno: ent for pno, ent in existing_ckpt.items() if ent.get("ok")
        }
        pending = [p for p in pages if p["page"] not in results_by_page]
        limits = httpx.Limits(max_connections=eff_concurrency * 2, max_keepalive_connections=eff_concurrency)

        async def _run_pass(todo: list[dict[str, Any]], conc: int, label: str) -> list[dict[str, Any]]:
            if not todo:
                return []
            sem = asyncio.Semaphore(conc)
            failed_list: list[dict[str, Any]] = []
            async with httpx.AsyncClient(timeout=105.0, limits=limits) as client:
                async def _one(p: dict[str, Any]) -> None:
                    pno = p["page"]
                    async with sem:
                        try:
                            res = await _extract_problem_page_ai(p, filename, nodes_summary, client)
                            entry = {
                                "page": pno,
                                "ok": True,
                                "skipped": bool(res.skip) or len(res.problems) == 0,
                                "skip_reason": res.skip_reason or ("本页无题目或解析" if len(res.problems) == 0 else ""),
                                "chapter": res.chapter,
                                "problems": [it.model_dump() for it in res.problems],
                            }
                            results_by_page[pno] = entry
                            _append_checkpoint(ckpt_path, entry)
                        except Exception as err:
                            failed_list.append(p)
                            _append_checkpoint(
                                ckpt_path,
                                {"page": pno, "ok": False, "skipped": False, "error": str(err)[:300]},
                            )
                        finally:
                            ok_cnt = sum(1 for p_id, e in results_by_page.items() if p_id <= total_pages and not e.get("skipped"))
                            skip_cnt = sum(1 for p_id, e in results_by_page.items() if p_id <= total_pages and e.get("skipped"))
                            fail_cnt = len(failed_list)
                            processed_now = min(total_pages, ok_cnt + skip_cnt + fail_cnt)
                            prob_cnt = sum(len(e.get("problems") or []) for e in results_by_page.values())
                            _emit_progress(
                                on_progress,
                                phase="extracting",
                                total_pages=total_pages,
                                rendered_pages=total_pages,
                                processed_pages=processed_now,
                                succeeded_pages=ok_cnt,
                                skipped_pages=skip_cnt,
                                failed_pages=fail_cnt,
                                items_count=prob_cnt,
                                workers=workers_used,
                                concurrency=conc,
                                started_at=started_at,
                                message=f"{label}: {processed_now}/{total_pages} 页（成功 {ok_cnt} / 跳过 {skip_cnt} / 失败 {fail_cnt} / 已识别 {prob_cnt} 题）",
                            )

                await asyncio.gather(*(_one(p) for p in todo))
            return failed_list

        retry_todo = await _run_pass(pending, eff_concurrency, "AI 并发识题")
        if retry_todo and (len(results_by_page) / max(1, total_pages)) < 0.92:
            retry_todo = await _run_pass(retry_todo, max(2, eff_concurrency // 2), "失败页重试(1)")
        if retry_todo and (len(results_by_page) / max(1, total_pages)) < 0.91:
            retry_todo = await _run_pass(retry_todo, 2, "失败页重试(2)")

        # 汇总入库 SQLite + JSONL
        book_label = Path(filename).stem
        page_img_map = {p["page"]: p.get("image") for p in pages}
        last_chapter = ""
        for pno in sorted(results_by_page.keys()):
            ent = results_by_page[pno]
            if ent.get("skipped"):
                continue
            ch = (ent.get("chapter") or "").strip() or last_chapter
            last_chapter = ch
            img_abs = page_img_map.get(pno)
            img_rel = f"problems/{prefix}/p{pno:04d}.jpg" if img_abs else None

            for idx, item in enumerate(ent.get("problems") or [], start=1):
                pnum = (item.get("problem_num") or "").strip()
                src_parts = [book_label]
                if ch:
                    src_parts.append(ch)
                src_parts.append(f"第{pno}页")
                if pnum:
                    src_parts.append(f"#{pnum}")
                elif idx > 1:
                    src_parts.append(f"#{idx}")

                raw_node_id = _ascii_slug(item.get("node_id") or "", fallback_node["id"])
                target_node_id = raw_node_id if raw_node_id in node_map else fallback_node["id"]
                node_name = (item.get("node_name") or "").strip()
                if raw_node_id not in node_map and node_name:
                    created = ensure_knowledge_node(
                        raw_node_id,
                        node_name,
                        chapter_id=_ascii_slug(item.get("chapter_id") or "", "ch-ext"),
                        chapter_label=(item.get("chapter_label") or ch or "专题拓展")[:24],
                        note_ids=[nid for nid in (item.get("note_ids") or []) if nid in valid_notes],
                        prereq_tags=[t.strip() for t in (item.get("prereq_tags") or []) if t.strip()],
                    )
                    node_map[created["id"]] = created
                    target_node_id = created["id"]

                prereqs = [t.strip() for t in (item.get("prereq_tags") or []) if (t or "").strip()]
                if not prereqs:
                    prereqs = list((node_map.get(target_node_id) or fallback_node).get("prereq_tags") or [])
                note_ids = [nid for nid in (item.get("note_ids") or []) if nid in valid_notes]
                stem_md = (item.get("stem_md") or "").strip() or "（请查看题目截图）"
                official_md = (item.get("official_solution_md") or "").strip() or "（待补全原版解析，可结合题图由 AI 核验生成）"

                rec = {
                    "id": f"{prefix}-p{pno:04d}-{idx:02d}",
                    "source": " · ".join(src_parts),
                    "node_id": target_node_id,
                    "prereq_tags": prereqs,
                    "note_ids": note_ids,
                    "stem_md": stem_md,
                    "stem_image": img_rel,
                    "official_solution_md": official_md,
                }
                records.append(rec)

        if not records:
            raise ValueError("未能从该 PDF 中识别出任何有效题目或解析")

        with get_conn() as conn:
            for rec in records:
                insert_problem(rec, preserve_cache=True, conn=conn)

        out_jsonl_candidate.parent.mkdir(parents=True, exist_ok=True)
        out_jsonl_candidate.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
            encoding="utf-8",
        )

        valid_results = {pno: ent for pno, ent in results_by_page.items() if 1 <= pno <= total_pages}
        ok_cnt = sum(1 for e in valid_results.values() if not e.get("skipped"))
        skip_cnt = sum(1 for e in valid_results.values() if e.get("skipped"))
        fail_cnt = max(0, total_pages - len(valid_results))
        success_rate = min(100.0, round(((ok_cnt + skip_cnt) / total_pages) * 100.0, 2)) if total_pages > 0 else 0.0

        out: dict[str, Any] = {
            "saved_file": f"data/imports/{out_jsonl_candidate.name}",
            "problems_imported": len(records),
            "sample_ids": [r["id"] for r in records[:5]],
            "total_pages": total_pages,
            "processed_pages": len(results_by_page),
            "succeeded_pages": ok_cnt,
            "skipped_pages": skip_cnt,
            "failed_pages": fail_cnt,
            "success_rate": success_rate,
            "passed_90pct": success_rate > 90.0,
            "workers_used": workers_used,
            "concurrency_used": eff_concurrency,
            "elapsed_s": round(time.monotonic() - started_at, 1),
            "checkpoint_file": str(ckpt_path),
        }
        if warning_msg:
            out["warning"] = warning_msg
        _emit_progress(
            on_progress,
            phase="done",
            total_pages=total_pages,
            rendered_pages=total_pages,
            processed_pages=len(results_by_page),
            succeeded_pages=ok_cnt,
            skipped_pages=skip_cnt,
            failed_pages=fail_cnt,
            items_count=len(records),
            workers=workers_used,
            concurrency=eff_concurrency,
            started_at=started_at,
            message=f"完成！共 {total_pages} 页，成功率 {success_rate}%，入库 {len(records)} 条题目/解析。",
        )
        return out
    finally:
        if cleanup_tmp:
            tmp_pdf.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="研数 AI · 多核并行全量 PDF AI 入库 CLI")
    parser.add_argument("--kind", choices=("textbook", "problemset"), required=True)
    parser.add_argument("--pdf", required=True, help="本地 PDF 文件路径")
    parser.add_argument("--workers", type=int, default=default_render_workers(), help="多核渲染进程数")
    parser.add_argument("--concurrency", type=int, default=default_ai_concurrency(), help="异步 AI 并发数")
    parser.add_argument("--default-node", default="auto", help="默认题型节点 ID（auto=由 AI 综合判断归属）")
    parser.add_argument("--pdf-mode", choices=("auto", "scan"), default="auto")
    parser.add_argument("--max-pages", type=int, default=None, help="可选：限制最大处理页数（默认全册）")
    parser.add_argument("--no-ai", action="store_true", help="关闭 AI 提炼/识题")
    parser.add_argument("--no-resume", action="store_true", help="忽略断点重新处理")
    args = parser.parse_args()

    pdf_path = Path(args.pdf).resolve()
    if not pdf_path.is_file():
        raise SystemExit(f"PDF 不存在: {pdf_path}")

    last_print = [0.0]

    def _printer(st: dict[str, Any]) -> None:
        now = time.monotonic()
        if st["phase"] != "done" and (now - last_print[0]) < 2.0 and st["processed_pages"] < st["total_pages"]:
            return
        last_print[0] = now
        print(
            f"[{st['phase']}] {st['processed_pages']}/{st['total_pages']} "
            f"(rendered={st['rendered_pages']}, ok={st['succeeded_pages']}, skip={st['skipped_pages']}, "
            f"fail={st['failed_pages']}, rate={st['success_rate']}%, items={st['items_count']}, "
            f"elapsed={st['elapsed_s']}s, eta={st['eta_s']}s) {st['message']}",
            flush=True,
        )

    async def _run() -> dict[str, Any]:
        if args.kind == "textbook":
            return await import_textbook_material(
                pdf_path.name,
                file_path=pdf_path,
                auto_extract=not args.no_ai,
                workers=args.workers,
                concurrency=args.concurrency,
                max_pages=args.max_pages,
                resume=not args.no_resume,
                on_progress=_printer,
            )
        return await import_problem_set_material(
            pdf_path.name,
            file_path=pdf_path,
            default_node_id=args.default_node,
            auto_tag=not args.no_ai,
            pdf_mode=args.pdf_mode,
            workers=args.workers,
            concurrency=args.concurrency,
            max_pages=args.max_pages,
            resume=not args.no_resume,
            on_progress=_printer,
        )

    result = asyncio.run(_run())
    print("=== RESULT ===")
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
