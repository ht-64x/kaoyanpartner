from __future__ import annotations

import base64
import html as html_lib
import json
import mimetypes
import os
import re
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from backend.config import SETTINGS
from backend.db import get_node
from backend.notes_loader import assemble_notes_for_problem

VALID_STYLES = ("worksheet", "handout", "blind_test")

_STYLE_LABELS = {
    "worksheet": "刷题练习卷",
    "handout": "专题讲义版",
    "blind_test": "无标签混编小测",
}

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fa5_-]+")
_MATH_PROTECT_RE = re.compile(
    r"(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$(?!\s)(?:\\.|[^$\\])+\$)"
)


def _md_to_print_html(raw_text: str) -> str:
    """安全转义并保留代码片段、LaTeX 块与基础加粗/换行，供离线 KaTeX 自动渲染。"""
    text = str(raw_text or "").strip()
    code_tokens: list[str] = []
    math_tokens: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(m.group(1))
        return f"@@CODE_{idx}@@"

    def _stash_math(m: re.Match[str]) -> str:
        idx = len(math_tokens)
        math_tokens.append(m.group(0))
        return f"@@MATH_{idx}@@"

    # 先保护行内代码，防止 `$a$` 被误提取为数学公式
    protected = re.sub(r"`([^`]+)`", _stash_code, text)
    protected = _MATH_PROTECT_RE.sub(_stash_math, protected)
    escaped = html_lib.escape(protected)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = escaped.replace("\n", "<br/>")
    escaped = re.sub(r"@@CODE_(\d+)@@", lambda m: f"<code>{html_lib.escape(code_tokens[int(m.group(1))])}</code>", escaped)
    return re.sub(r"@@MATH_(\d+)@@", lambda m: html_lib.escape(math_tokens[int(m.group(1))]), escaped)


def _image_to_data_uri(stem_image: str | None) -> str | None:
    if not stem_image:
        return None
    cand = Path(stem_image)
    if not cand.is_absolute():
        cand = SETTINGS.images_dir / stem_image
    if not cand.exists() or not cand.is_file():
        return None
    mime, _ = mimetypes.guess_type(str(cand))
    if not mime:
        mime = "image/png"
    b64 = base64.b64encode(cand.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _calc_workspace_mm(prob: dict[str, Any], base_mm: int) -> int:
    stem = str(prob.get("stem_md") or "")
    if any(kw in stem for kw in ("证明", "数列", "递推", "分段函数")):
        return max(base_mm, 68)
    if prob.get("stem_image"):
        return max(base_mm, 48)
    return max(20, min(110, base_mm))


def _build_print_html(
    *,
    title: str,
    subtitle: str,
    style: str,
    problems: list[dict[str, Any]],
    notes: list[dict[str, Any]],
    blind_mode: bool,
    include_notes: bool,
    include_answers: bool,
    workspace_mm: int,
) -> str:
    katex_dir = (SETTINGS.frontend_dir / "vendor" / "katex").resolve()
    katex_css = (katex_dir / "katex.min.css").as_uri()
    katex_js = (katex_dir / "katex.min.js").as_uri()
    auto_render_js = (katex_dir / "auto-render.min.js").as_uri()

    style_label = _STYLE_LABELS.get(style, "刷题练习卷")
    is_blind = blind_mode or style == "blind_test"
    show_notes = include_notes and (not is_blind) and bool(notes) and style == "handout"

    notes_html = ""
    if show_notes:
        items = []
        for n in notes:
            items.append(
                f"""
                <div class="note-card">
                  <div class="note-title">《{html_lib.escape(n['title'])}》</div>
                  <div class="note-row"><span class="nk">触发特征</span><span class="nv">{_md_to_print_html(n['trigger'])}</span></div>
                  <div class="note-row"><span class="nk">核心公式</span><span class="nv">{_md_to_print_html(n['formula'])}</span></div>
                  <div class="note-row"><span class="nk">典型反例</span><span class="nv warn">{_md_to_print_html(n['counter'])}</span></div>
                </div>
                """
            )
        notes_html = f"""
        <section class="sec-block">
          <h2 class="sec-title">一、课堂二级结论速览</h2>
          {''.join(items)}
        </section>
        """

    prob_sec_num = "二、" if show_notes else ""
    prob_items: list[str] = []
    for idx, p in enumerate(problems, start=1):
        meta_parts: list[str] = []
        if is_blind:
            meta_parts.append("混编练习")
        else:
            meta_parts.append(str(p.get("source") or "题库真题"))
            if p.get("is_isomorphic"):
                meta_parts.append("AI 同构微调")
            tags = p.get("prereq_tags") or []
            if tags:
                meta_parts.append(" / ".join(str(t) for t in tags[:3]))
        meta_text = " · ".join(meta_parts)

        img_uri = _image_to_data_uri(p.get("stem_image"))
        img_html = f'<div class="q-img"><img src="{img_uri}" alt="题目插图" /></div>' if img_uri else ""
        ws_mm = _calc_workspace_mm(p, workspace_mm)

        prob_items.append(
            f"""
            <article class="q-item">
              <div class="q-head">
                <span class="q-num">{idx}.</span>
                <span class="q-meta">{html_lib.escape(meta_text)}</span>
              </div>
              <div class="q-stem">{_md_to_print_html(p.get('stem_md') or '')}</div>
              {img_html}
              <div class="q-space" style="height: {ws_mm}mm;"></div>
            </article>
            """
        )

    answers_html = ""
    if include_answers:
        ans_items: list[str] = []
        for idx, p in enumerate(problems, start=1):
            node = get_node(p["node_id"]) if p.get("node_id") else None
            node_name = node["name"] if node else p.get("node_id", "")
            iso_tag = " · AI 同构微调" if p.get("is_isomorphic") else ""
            ans_items.append(
                f"""
                <div class="ans-item">
                  <div class="ans-head">
                    <strong>{idx}.</strong>
                    <span class="ans-meta">{html_lib.escape(str(p.get('source') or ''))} · {html_lib.escape(node_name)}{iso_tag}</span>
                  </div>
                  <div class="ans-body">{_md_to_print_html(p.get('official_solution_md') or '（暂无官方解析）')}</div>
                </div>
                """
            )
        answers_html = f"""
        <section class="answers-page">
          <h2 class="sec-title">参考答案与老师原版解析</h2>
          <p class="ans-tip">先独立完成前面作答区，再翻至此页核对关键步骤、符号与最终数值。</p>
          {''.join(ans_items)}
        </section>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>{html_lib.escape(title)}</title>
  <link rel="stylesheet" href="{katex_css}" />
  <style>
    @page {{
      size: A4;
      margin: 15mm 14mm 15mm 14mm;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      font-family: "Microsoft YaHei", "PingFang SC", "SimSun", sans-serif;
      font-size: 13px;
      line-height: 1.65;
      color: #111827;
      margin: 0;
      padding: 0;
      background: #ffffff;
    }}
    .doc-header {{
      text-align: center;
      padding-bottom: 4mm;
      margin-bottom: 5mm;
      border-bottom: 1.5px solid #1f2937;
    }}
    .doc-title {{
      margin: 0;
      font-size: 19px;
      font-weight: 700;
      letter-spacing: 0.02em;
      color: #0f172a;
    }}
    .doc-meta {{
      margin-top: 2mm;
      font-size: 11px;
      color: #4b5563;
    }}
    .sec-title {{
      font-size: 14px;
      font-weight: 700;
      color: #0f172a;
      margin: 4mm 0 3mm;
      padding-left: 2.5mm;
      border-left: 3px solid #1f2937;
      page-break-after: avoid;
      break-after: avoid;
    }}
    .note-card {{
      border: 0.8px solid #d1d5db;
      border-radius: 4px;
      padding: 2.6mm 3.5mm;
      margin-bottom: 2.6mm;
      background: #f9fafb;
      page-break-inside: avoid;
      break-inside: avoid;
      font-size: 11.8px;
      line-height: 1.55;
    }}
    .note-title {{
      font-weight: 700;
      color: #111827;
      margin-bottom: 1mm;
    }}
    .note-row {{
      display: flex;
      gap: 6px;
      margin: 0.5mm 0;
    }}
    .nk {{
      color: #4b5563;
      min-width: 52px;
      flex-shrink: 0;
      font-weight: 600;
    }}
    .nv {{ color: #1f2937; }}
    .nv.warn {{ color: #374151; }}
    .q-item {{
      margin: 0 0 3mm;
      padding: 2.2mm 0 1mm;
      border-bottom: 0.6px dashed #d1d5db;
      page-break-inside: avoid;
      break-inside: avoid;
    }}
    .q-item:last-of-type {{
      border-bottom: none;
    }}
    .q-head {{
      display: flex;
      align-items: baseline;
      gap: 8px;
      margin-bottom: 1.2mm;
    }}
    .q-num {{
      font-size: 14px;
      font-weight: 700;
      color: #0f172a;
    }}
    .q-meta {{
      font-size: 10.5px;
      color: #6b7280;
    }}
    .q-stem {{
      font-size: 13.5px;
      line-height: 1.75;
      color: #111827;
    }}
    .q-stem .katex-display {{
      margin: 2.2mm 0;
    }}
    .q-img {{
      margin: 2mm 0;
      text-align: center;
    }}
    .q-img img {{
      max-width: 90%;
      max-height: 60mm;
      object-fit: contain;
    }}
    .q-space {{
      width: 100%;
    }}
    .answers-page {{
      page-break-before: always;
      break-before: page;
    }}
    .ans-tip {{
      font-size: 11px;
      color: #6b7280;
      margin: 0 0 3mm;
    }}
    .ans-item {{
      padding: 2.4mm 0;
      border-bottom: 0.6px solid #e5e7eb;
      page-break-inside: avoid;
      break-inside: avoid;
      font-size: 12px;
      line-height: 1.65;
    }}
    .ans-head {{
      display: flex;
      align-items: baseline;
      gap: 8px;
      margin-bottom: 0.8mm;
    }}
    .ans-meta {{
      font-size: 10.5px;
      color: #6b7280;
    }}
    .ans-body .katex-display {{
      margin: 1.5mm 0;
    }}
    code {{
      font-family: Consolas, monospace;
      font-size: 0.92em;
      background: #f3f4f6;
      padding: 0 3px;
      border-radius: 3px;
    }}
    .katex {{
      font-size: 1.04em;
    }}
  </style>
</head>
<body>
  <header class="doc-header">
    <h1 class="doc-title">{html_lib.escape(title)}</h1>
    <div class="doc-meta">{html_lib.escape(subtitle)} · {html_lib.escape(style_label)} · 共 {len(problems)} 题</div>
  </header>
  {notes_html}
  <section class="sec-block">
    <h2 class="sec-title">{prob_sec_num}习题练习（请在空白处手写推导）</h2>
    {''.join(prob_items)}
  </section>
  {answers_html}
  <script src="{katex_js}"></script>
  <script src="{auto_render_js}"></script>
  <script>
    if (typeof renderMathInElement === "function") {{
      renderMathInElement(document.body, {{
        delimiters: [
          {{ left: "$$", right: "$$", display: true }},
          {{ left: "$", right: "$", display: false }},
          {{ left: "\\\\[", right: "\\\\]", display: true }},
          {{ left: "\\\\(", right: "\\\\)", display: false }}
        ],
        throwOnError: false,
        strict: false
      }});
    }}
  </script>
</body>
</html>
"""


def _meta_file(exports_dir: Path) -> Path:
    return exports_dir / "exports_meta.json"


def _record_export_meta(exports_dir: Path, entry: dict[str, Any]) -> None:
    mf = _meta_file(exports_dir)
    items: list[dict[str, Any]] = []
    if mf.exists():
        try:
            items = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            items = []
    items = [x for x in items if x.get("filename") != entry["filename"]]
    items.insert(0, entry)
    tmp_mf = mf.with_suffix(".json.tmp")
    tmp_mf.write_text(json.dumps(items[:50], ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_mf.replace(mf)


def list_exported_pdfs(exports_dir: Path | None = None) -> list[dict[str, Any]]:
    folder = exports_dir or SETTINGS.exports_dir
    mf = _meta_file(folder)
    if not mf.exists():
        return []
    try:
        items = json.loads(mf.read_text(encoding="utf-8"))
    except Exception:
        return []
    return [x for x in items if (folder / str(x.get("filename", ""))).exists()]


def export_problems_to_pdf(
    problems: list[dict[str, Any]],
    *,
    title: str = "考研数学定制练习卷",
    style: str = "worksheet",
    blind_mode: bool = False,
    include_notes: bool = True,
    include_answers: bool = True,
    workspace_mm: int = 52,
    exports_dir: Path | None = None,
) -> dict[str, Any]:
    """
    使用本地离线 KaTeX + 本机 Edge 无头打印，将题目列表导出为 A4 可打印 PDF。
    """
    if not problems:
        raise ValueError("题目列表为空，无法生成 PDF")

    browser_exe = SETTINGS.edge_exe
    if not browser_exe or not Path(browser_exe).exists():
        raise RuntimeError("未检测到本机 Microsoft Edge 或 Chrome，无法执行无头 PDF 打印")

    norm_style = style if style in VALID_STYLES else "worksheet"
    is_blind = bool(blind_mode or norm_style == "blind_test")

    # 收集关联的 0-RAG 静态《课堂二级结论》笔记（供 handout 专题讲义版）
    notes: list[dict[str, Any]] = []
    if include_notes and norm_style == "handout" and not is_blind:
        all_tags: list[str] = []
        all_nids: list[str] = []
        for p in problems:
            all_tags.extend(p.get("prereq_tags") or [])
            all_nids.extend(p.get("note_ids") or [])
        _, notes = assemble_notes_for_problem(all_tags, all_nids, max_chapters=3)

    target_dir = exports_dir or SETTINGS.exports_dir
    html_dir = target_dir / "_html"
    target_dir.mkdir(parents=True, exist_ok=True)
    html_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_title = _SAFE_NAME_RE.sub("_", title.strip()).strip("_")[:28] or "worksheet"
    uid = uuid.uuid4().hex[:4]
    filename = f"{safe_title}_{ts}_{uid}.pdf"
    pdf_path = (target_dir / filename).resolve()
    html_path = (html_dir / f"{safe_title}_{ts}_{uid}.html").resolve()

    subtitle = f"生成日期：{datetime.now().strftime('%Y-%m-%d %H:%M')}"
    html_content = _build_print_html(
        title=title.strip() or "考研数学定制练习卷",
        subtitle=subtitle,
        style=norm_style,
        problems=problems,
        notes=notes,
        blind_mode=is_blind,
        include_notes=include_notes,
        include_answers=include_answers,
        workspace_mm=workspace_mm,
    )
    html_path.write_text(html_content, encoding="utf-8")

    cmd = [
        browser_exe,
        "--headless=new",
        "--disable-gpu",
        "--no-pdf-header-footer",
        "--allow-file-access-from-files",
        "--virtual-time-budget=5000",
        f"--print-to-pdf={pdf_path}",
        html_path.as_uri(),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, creationflags=creationflags)
    # 偶发 Edge 异步刷盘稍慢，短轮询确认
    for _ in range(10):
        if pdf_path.exists() and pdf_path.stat().st_size > 2048:
            break
        time.sleep(0.2)

    if not pdf_path.exists() or pdf_path.stat().st_size <= 2048:
        raise RuntimeError(f"Edge PDF 导出失败 (rc={res.returncode}): {res.stderr[:400]}")
    header = pdf_path.read_bytes()[:5]
    if header != b"%PDF-":
        raise RuntimeError("生成的输出不是合法 PDF 文件")

    encoded_name = quote(filename)
    size_kb = round(pdf_path.stat().st_size / 1024, 1)
    entry = {
        "filename": filename,
        "title": title.strip() or "考研数学定制练习卷",
        "style": norm_style,
        "style_label": _STYLE_LABELS.get(norm_style, "刷题练习卷"),
        "problem_count": len(problems),
        "blind_mode": is_blind,
        "include_notes": bool(include_notes and norm_style == "handout" and not is_blind and notes),
        "include_answers": bool(include_answers),
        "size_kb": size_kb,
        "download_url": f"/api/exports/{encoded_name}",
        "preview_url": f"/api/exports/{encoded_name}?inline=1",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _record_export_meta(target_dir, entry)
    return {**entry, "abs_path": str(pdf_path)}
