from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from backend.config import SETTINGS
from backend.db import ensure_knowledge_node, ensure_schema, list_nodes
from backend.importer import FIXED_NODES, import_jsonl, seed_fixed_nodes


def _pick_image_rel(question: dict[str, Any]) -> str | None:
    for key in ("fallback_path", "snap_path"):
        val = (question.get(key) or "").strip()
        if val:
            return val.replace("\\", "/")
    figs = question.get("figs") or []
    if isinstance(figs, list) and figs:
        return str(figs[0]).replace("\\", "/")
    return None


def _default_node_for_text(text: str, fallback_node: str) -> str:
    lower = (text or "").lower()
    if "变限积分" in lower or ("\\int_0^x" in lower and "lim" in lower):
        return "var-integral-limit"
    if "区间再现" in lower or ("\\int_0" in lower and "sin" in lower and "cos" in lower):
        return "integral-symmetry"
    if "中值" in lower or "证明" in lower and "f'" in lower:
        return "mvt-aux"
    if "导数定义" in lower or "分段" in lower:
        return "deriv-def-piecewise"
    if "数列" in lower or "x_{n+1}" in lower:
        return "limit-seq-monotone"
    if "等价" in lower or "e^{\\sin" in lower:
        return "equiv-trap"
    if "洛必达" in lower:
        return "lopital-basic"
    if "泰勒" in lower or "lim" in lower:
        return "limit-taylor"
    return fallback_node


async def _auto_tag_record(record: dict[str, Any], image_abs: Path | None) -> dict[str, Any]:
    """调用本地 Magpie 模型自动将切题结果归类到固定题型树并补全后台解析。"""
    from pydantic import BaseModel, Field

    from backend.llm_client import encode_image_to_data_url, llm_client
    from backend.notes_loader import load_all_notes
    from backend.prompts import build_bridge_tagger_prompt

    class TagResult(BaseModel):
        node_id: str
        node_name: str = ""
        chapter_id: str = "ch-ext"
        chapter_label: str = "专题拓展"
        prereq_tags: list[str] = Field(default_factory=list)
        note_ids: list[str] = Field(default_factory=list)
        stem_md: str = ""
        official_solution_md: str = ""

    existing_nodes = list_nodes() or FIXED_NODES
    valid_nodes = {n["id"] for n in existing_nodes} | {n["id"] for n in FIXED_NODES}
    valid_notes = set(load_all_notes().keys())
    sys_prompt = build_bridge_tagger_prompt(existing_nodes, list(load_all_notes().values()))

    content: list[dict[str, Any]] | str
    user_text = f"原题文本：{record['stem_md']}\n原题参考答案（可能为空）：{record.get('_raw_answer', '')}"
    if image_abs and image_abs.exists():
        data_url = encode_image_to_data_url(image_abs)
        content = [
            {"type": "text", "text": user_text + "\n请结合题目截图识别公式并完成归类与解析。"},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
    else:
        content = user_text

    res: TagResult = await llm_client.chat_json(
        [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": content},
        ],
        validator=TagResult,
        retries=2,
        temperature=0.1,
    )

    if res.node_id in valid_nodes:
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
        filtered_notes = [nid for nid in res.note_ids if nid in valid_notes]
        if filtered_notes:
            record["note_ids"] = filtered_notes
    if res.stem_md.strip():
        record["stem_md"] = res.stem_md.strip()
    if res.official_solution_md.strip():
        record["official_solution_md"] = res.official_solution_md.strip()
    return record


def _extract_bundle_records(
    bundle_zip: Path | str,
    prefix: str,
    *,
    default_node_id: str = "limit-taylor",
    default_prereq_tags: list[str] | None = None,
    problems_img_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> tuple[Path, dict[str, Any], list[dict[str, Any]], int]:
    bundle_path = Path(bundle_zip)
    if not bundle_path.exists():
        raise FileNotFoundError(f"bundle zip 不存在: {bundle_path}")

    all_nodes = list_nodes(db_path) if (db_path is None or Path(db_path).exists()) else []
    node_defaults = {n["id"]: n for n in FIXED_NODES}
    for n in all_nodes:
        node_defaults.setdefault(n["id"], n)
    if default_node_id not in node_defaults:
        raise ValueError(f"非法的 default_node_id: {default_node_id}")

    img_root = Path(problems_img_dir) if problems_img_dir is not None else SETTINGS.problems_img_dir
    dest_img_dir = img_root / prefix
    dest_img_dir.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    copied_images = 0

    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = set(zf.namelist())
        if "questions.jsonl" not in names:
            raise ValueError("无效的 scan_bundle_v1：缺少 questions.jsonl")

        manifest = json.loads(zf.read("manifest.json").decode("utf-8")) if "manifest.json" in names else {}
        q_lines = zf.read("questions.jsonl").decode("utf-8").splitlines()

        for idx, raw in enumerate(q_lines, start=1):
            line = raw.strip()
            if not line:
                continue
            q = json.loads(line)
            qid = str(q.get("id") or f"{prefix}-q{idx:03d}")
            safe_id = f"{prefix}-{qid}" if not qid.startswith(prefix) else qid

            stem = (q.get("stem") or q.get("stem_md") or "").strip()
            raw_ans = (q.get("answer") or q.get("official_solution_md") or "").strip()
            source_label = q.get("unit") or q.get("source") or prefix
            q_num = q.get("q_num")
            source_str = f"{source_label} · #{q_num}" if q_num else str(source_label)

            stem_image_rel: str | None = None
            image_abs: Path | None = None
            asset_rel = _pick_image_rel(q)
            if asset_rel:
                arc_candidates = [f"assets/{asset_rel}", asset_rel]
                for arc in arc_candidates:
                    if arc in names:
                        ext = Path(arc).suffix or ".png"
                        out_name = f"{safe_id}{ext}"
                        out_file = dest_img_dir / out_name
                        out_file.write_bytes(zf.read(arc))
                        stem_image_rel = f"problems/{prefix}/{out_name}"
                        image_abs = out_file
                        copied_images += 1
                        break

            guessed_node = _default_node_for_text(stem, default_node_id)
            n_info = node_defaults.get(guessed_node) or node_defaults[default_node_id]
            prereq = list(default_prereq_tags) if default_prereq_tags else list(n_info["prereq_tags"])

            rec: dict[str, Any] = {
                "id": safe_id,
                "source": source_str,
                "node_id": guessed_node,
                "prereq_tags": prereq,
                "note_ids": list(n_info["note_ids"]),
                "stem_md": stem or "（请查看题目截图）",
                "stem_image": stem_image_rel,
                "official_solution_md": raw_ans or "（待补全官方解析，可结合原题截图用 AI 生成并核验）",
                "_raw_answer": raw_ans,
                "_image_abs": str(image_abs) if image_abs else None,
            }
            records.append(rec)

    return bundle_path, manifest, records, copied_images


def _finalize_bundle_records(
    bundle_path: Path,
    manifest: dict[str, Any],
    records: list[dict[str, Any]],
    copied_images: int,
    prefix: str,
    *,
    import_to_db: bool = False,
    out_jsonl: Path | str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    jsonl_dest = Path(out_jsonl) if out_jsonl is not None else (SETTINGS.imports_dir / f"{prefix}.jsonl")
    jsonl_dest.parent.mkdir(parents=True, exist_ok=True)

    cleaned_records: list[dict[str, Any]] = [
        {k: v for k, v in rec.items() if not k.startswith("_")}
        for rec in records
    ]
    jsonl_dest.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in cleaned_records) + ("\n" if cleaned_records else ""),
        encoding="utf-8",
    )

    imported_count = 0
    if import_to_db:
        ensure_schema(db_path)
        seed_fixed_nodes(db_path)
        imported_count = import_jsonl(jsonl_dest, db_path=db_path)

    return {
        "bundle": str(bundle_path),
        "protocol": manifest.get("protocol", "unknown"),
        "out_jsonl": str(jsonl_dest),
        "questions_count": len(cleaned_records),
        "copied_images": copied_images,
        "imported_count": imported_count,
    }


async def _tag_records_async(records: list[dict[str, Any]]) -> None:
    sem = asyncio.Semaphore(4)

    async def _one(rec: dict[str, Any]) -> None:
        async with sem:
            img_p = Path(rec["_image_abs"]) if rec.get("_image_abs") else None
            try:
                await _auto_tag_record(rec, img_p)
            except Exception as err:
                print(f"[WARN] scan_bundle 单题自动标注失败 ({rec.get('id')}): {err}")

    await asyncio.gather(*(_one(rec) for rec in records))


async def convert_bundle_to_jsonl_async(
    bundle_zip: Path | str,
    prefix: str,
    *,
    default_node_id: str = "limit-taylor",
    default_prereq_tags: list[str] | None = None,
    auto_tag: bool = False,
    import_to_db: bool = False,
    out_jsonl: Path | str | None = None,
    problems_img_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """异步版 convert_bundle_to_jsonl，避免在 FastAPI 运行中事件循环内触发 asyncio.run() 崩溃。"""
    bundle_path, manifest, records, copied_images = await asyncio.to_thread(
        _extract_bundle_records,
        bundle_zip,
        prefix,
        default_node_id=default_node_id,
        default_prereq_tags=default_prereq_tags,
        problems_img_dir=problems_img_dir,
        db_path=db_path,
    )
    if auto_tag and records:
        await _tag_records_async(records)
    return await asyncio.to_thread(
        _finalize_bundle_records,
        bundle_path,
        manifest,
        records,
        copied_images,
        prefix,
        import_to_db=import_to_db,
        out_jsonl=out_jsonl,
        db_path=db_path,
    )


def convert_bundle_to_jsonl(
    bundle_zip: Path | str,
    prefix: str,
    *,
    default_node_id: str = "limit-taylor",
    default_prereq_tags: list[str] | None = None,
    auto_tag: bool = False,
    import_to_db: bool = False,
    out_jsonl: Path | str | None = None,
    problems_img_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """
    只读解析家教 scan_engine 产出的 scan_bundle_v1 zip 包：
    - 复制题目贴图/快照至 data/images/problems/<prefix>/
    - 转换并写出 data/imports/<prefix>.jsonl
    - 可选 --auto-tag 调本地模型归类与生成解析
    - 可选 --import-db 直接幂等导入 kaoyan.db
    """
    bundle_path, manifest, records, copied_images = _extract_bundle_records(
        bundle_zip,
        prefix,
        default_node_id=default_node_id,
        default_prereq_tags=default_prereq_tags,
        problems_img_dir=problems_img_dir,
        db_path=db_path,
    )
    if auto_tag and records:
        asyncio.run(_tag_records_async(records))
    return _finalize_bundle_records(
        bundle_path,
        manifest,
        records,
        copied_images,
        prefix,
        import_to_db=import_to_db,
        out_jsonl=out_jsonl,
        db_path=db_path,
    )


def _export_native_temp_db_to_bundle(temp_db: Path, temp_assets_dir: Path, out_bundle: Path) -> None:
    """将 ingest_native.py 写入隔离临时 SQLite 的题目打包为统一 scan_bundle_v1。"""
    questions: list[dict[str, Any]] = []
    # P1-1：使用 closing 立即释放 Windows SQLite 文件句柄（with sqlite3.connect 只提交不关闭）
    with contextlib.closing(sqlite3.connect(str(temp_db))) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM questions ORDER BY page, y_start").fetchall()
        for r in rows:
            d = dict(r)
            questions.append(d)

    with zipfile.ZipFile(out_bundle, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"protocol": "scan_bundle_v1", "mode": "native"}, ensure_ascii=False))
        zf.writestr(
            "questions.jsonl",
            "\n".join(json.dumps(q, ensure_ascii=False) for q in questions) + ("\n" if questions else ""),
        )
        for q in questions:
            rel = _pick_image_rel(q)
            if rel:
                cand = temp_assets_dir / rel
                if cand.exists():
                    zf.write(cand, arcname=f"assets/{rel}")


def _run_jiajiao_to_bundle(
    pdf: Path,
    jiajiao_dir: Path,
    prefix: str,
    mode: str,
    start_page: int,
    workers: int,
    tmp_dir: Path,
) -> Path:
    out_bundle = tmp_dir / f"bundle_{prefix}.zip"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    if mode == "scan":
        cmd = [
            SETTINGS.jiajiao_python,
            "-m",
            "skills.scan_engine.run_batch",
            "--pdf",
            str(pdf),
            "--subject",
            "数学",
            "--source-prefix",
            prefix,
            "--unit",
            pdf.stem,
            "--start-page",
            str(start_page),
            "--split-double",
            "off",
            "--formula-mode",
            "off",
            "--workers",
            str(workers),
            "--out-bundle",
            str(out_bundle),
        ]
        subprocess.run(cmd, cwd=str(jiajiao_dir), check=True, creationflags=creationflags)
    elif mode == "native":
        temp_db = tmp_dir / "native_temp.db"
        ingest_script = jiajiao_dir / "skills" / "pipeline" / "ingest_native.py"
        cmd = [
            SETTINGS.jiajiao_python,
            str(ingest_script),
            str(pdf),
            "--source-id",
            prefix,
            "--subject",
            "数学",
            "--db",
            str(temp_db),
            "--ocr-mode",
            "lazy",
            "--unit",
            pdf.stem,
        ]
        subprocess.run(cmd, cwd=str(jiajiao_dir), check=True, creationflags=creationflags)
        _export_native_temp_db_to_bundle(temp_db, jiajiao_dir / "01-题库" / "assets", out_bundle)
    else:
        raise ValueError(f"不支持的切题模式: {mode}，仅支持 scan | native")
    return out_bundle


async def ingest_pdf_via_jiajiao_async(
    pdf_path: Path | str,
    prefix: str,
    *,
    mode: str = "scan",
    default_node_id: str = "limit-taylor",
    start_page: int = 1,
    workers: int = 2,
    auto_tag: bool = False,
    import_to_db: bool = True,
) -> dict[str, Any]:
    pdf = Path(pdf_path).resolve()
    if not pdf.exists():
        raise FileNotFoundError(f"PDF 文件不存在: {pdf}")
    jiajiao_dir = SETTINGS.jiajiao_dir
    if not jiajiao_dir.exists():
        raise FileNotFoundError(f"未找到桌面家教目录: {jiajiao_dir}")

    with tempfile.TemporaryDirectory(prefix="kaoyan_tiku_") as tmp_str:
        tmp_dir = Path(tmp_str)
        out_bundle = await asyncio.to_thread(
            _run_jiajiao_to_bundle,
            pdf,
            jiajiao_dir,
            prefix,
            mode,
            start_page,
            workers,
            tmp_dir,
        )
        return await convert_bundle_to_jsonl_async(
            out_bundle,
            prefix,
            default_node_id=default_node_id,
            auto_tag=auto_tag,
            import_to_db=import_to_db,
        )


def ingest_pdf_via_jiajiao(
    pdf_path: Path | str,
    prefix: str,
    *,
    mode: str = "scan",
    default_node_id: str = "limit-taylor",
    start_page: int = 1,
    workers: int = 2,
    auto_tag: bool = False,
    import_to_db: bool = True,
) -> dict[str, Any]:
    """
    只读调用桌面「家教」切题生产线（绝不修改家教目录或 tiku.db），
    中间文件与输出全部落在 kaoyanpartner/data/ 下。
    """
    pdf = Path(pdf_path).resolve()
    if not pdf.exists():
        raise FileNotFoundError(f"PDF 文件不存在: {pdf}")
    jiajiao_dir = SETTINGS.jiajiao_dir
    if not jiajiao_dir.exists():
        raise FileNotFoundError(f"未找到桌面家教目录: {jiajiao_dir}")

    with tempfile.TemporaryDirectory(prefix="kaoyan_tiku_") as tmp_str:
        tmp_dir = Path(tmp_str)
        out_bundle = _run_jiajiao_to_bundle(
            pdf,
            jiajiao_dir,
            prefix,
            mode,
            start_page,
            workers,
            tmp_dir,
        )
        return convert_bundle_to_jsonl(
            out_bundle,
            prefix,
            default_node_id=default_node_id,
            auto_tag=auto_tag,
            import_to_db=import_to_db,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="复用桌面「家教」PDF 切题工作流并转为考研数学 JSONL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bundle = sub.add_parser("from-bundle", help="将 scan_bundle_v1 zip 转换为 data/imports/<prefix>.jsonl")
    p_bundle.add_argument("--bundle", required=True, help="bundle_*.zip 路径")
    p_bundle.add_argument("--prefix", required=True, help="题库前缀（如 wzx-ch01）")
    p_bundle.add_argument("--default-node", default="limit-taylor", help="默认题型节点 ID")
    p_bundle.add_argument("--auto-tag", action="store_true", help="调用本地 Magpie 自动归类并生成解析")
    p_bundle.add_argument("--import-db", action="store_true", help="转换后直接导入 data/kaoyan.db")

    p_pdf = sub.add_parser("ingest-pdf", help="只读调用桌面家教切题脚本解析 PDF 并入库")
    p_pdf.add_argument("--pdf", required=True, help="考研数学 PDF 文件路径")
    p_pdf.add_argument("--prefix", required=True, help="题库前缀（ASCII）")
    p_pdf.add_argument("--mode", choices=("scan", "native"), default="scan", help="scan=纯扫描套题, native=原生有文字层")
    p_pdf.add_argument("--default-node", default="limit-taylor", help="默认题型节点 ID")
    p_pdf.add_argument("--start-page", type=int, default=1, help="正文起始页")
    p_pdf.add_argument("--workers", type=int, default=2, help="多进程并发数")
    p_pdf.add_argument("--auto-tag", action="store_true", help="调用本地 Magpie 自动归类并生成解析")
    p_pdf.add_argument("--import-db", action="store_true", default=True, help="转换后直接导入 data/kaoyan.db")

    args = parser.parse_args()
    if args.cmd == "from-bundle":
        res = convert_bundle_to_jsonl(
            args.bundle,
            args.prefix,
            default_node_id=args.default_node,
            auto_tag=args.auto_tag,
            import_to_db=args.import_db,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "ingest-pdf":
        res = ingest_pdf_via_jiajiao(
            args.pdf,
            args.prefix,
            mode=args.mode,
            default_node_id=args.default_node,
            start_page=args.start_page,
            workers=args.workers,
            auto_tag=args.auto_tag,
            import_to_db=args.import_db,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
