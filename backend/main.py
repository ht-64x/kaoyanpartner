from __future__ import annotations

import asyncio
import base64
import io
import os
import re
import subprocess
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.agent import (
    handle_chat,
    suggest_review_for_problem,
    tool_build_board_hint,
    tool_build_board_skeleton,
    tool_record_attempt,
)
from backend.config import SETTINGS
from backend.db import (
    append_chat_message,
    backup_database,
    delete_chat_session,
    get_chat_session_messages,
    get_map_snapshot,
    get_problem,
    get_whitelist,
    list_chat_sessions,
    list_nodes,
    upsert_chat_session,
)
from backend.importer import CHAPTER_META, init_database, reset_attempts
from backend.llm_client import llm_client
from backend.notes_loader import get_note_by_id, load_all_notes
from backend.pdf_exporter import list_exported_pdfs
from backend.user_settings import get_public_settings, save_runtime_settings

_DATA_URL_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)
_ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    SETTINGS.ensure_dirs()
    init_database(seed_demo_attempts=False)
    backup_database(force=False)
    yield


app = FastAPI(title="研数 AI · 考研数学极简定制学习系统", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    # P0-6：仅允许本机回环地址来源，且不携带凭证（禁止 allow_origins=["*"] + credentials）
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    session_id: str = Field(default="default")
    message: str = Field(default="")
    image_path: str | None = None
    image_base64: str | None = None
    image_intent: str = Field(default="auto")  # auto | sketch | problem
    active_problem_id: str | None = None
    active_step_id: str | None = None
    recent_problem_ids: list[str] = Field(default_factory=list)
    blind_mode: bool = False


class AttemptRequest(BaseModel):
    problem_id: str
    node_id: str | None = None
    outcome: str  # ok | warn | bad | careless
    stuck_stage: str | None = None
    one_line_reason: str | None = None
    elapsed_seconds: int | None = None
    is_overtime: bool = False


class SuggestReviewRequest(BaseModel):
    session_id: str | None = None


class BoardRequest(BaseModel):
    force_refresh: bool = False
    session_id: str | None = None


class SettingsUpdateRequest(BaseModel):
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    persona_prompt: str | None = None
    theme: str | None = None
    reasoning_effort: str | None = None


class SettingsTestRequest(BaseModel):
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None


class SettingsModelsRequest(BaseModel):
    llm_base_url: str | None = None
    llm_api_key: str | None = None


_MAX_BASE64_IMAGE_BYTES = 20 * 1024 * 1024


def _save_base64_image(data_url_or_b64: str) -> str:
    """解码前端粘贴/拖入的 base64 图片并校验是真实可解析图片（P2 加固）。"""
    raw = data_url_or_b64.strip()
    if not raw:
        raise ValueError("图片数据为空")
    ext = ".png"
    m = _DATA_URL_RE.match(raw)
    if m:
        mime_sub = m.group(1).lower()
        ext = ".jpg" if mime_sub in ("jpeg", "jpg") else f".{mime_sub.split('+')[0]}"
        b64_data = m.group(2)
    else:
        b64_data = raw
    if ext not in _ALLOWED_EXT:
        ext = ".png"

    if len(b64_data) > int(_MAX_BASE64_IMAGE_BYTES * 1.45):
        raise ValueError("图片大小不能超过 20 MB")
    content = base64.b64decode(b64_data, validate=False)
    if not content:
        raise ValueError("图片数据为空")
    if len(content) > _MAX_BASE64_IMAGE_BYTES:
        raise ValueError("图片大小不能超过 20 MB")

    # 必须是能正常打开的真实图片，拒绝伪造/损坏载荷
    try:
        from PIL import Image

        with Image.open(io.BytesIO(content)) as probe:
            probe.verify()
    except Exception as err:
        raise ValueError(f"不是有效的图片文件: {err}") from err

    filename = f"sketch_{uuid.uuid4().hex[:12]}{ext}"
    dest = SETTINGS.sketches_dir / filename
    dest.write_bytes(content)
    return f"sketches/{filename}"


# ============================================================
# 核心 6 大接口（方案.md §5.5）
# ============================================================


@app.post("/api/chat")
async def api_chat(req: ChatRequest) -> dict[str, Any]:
    if not req.message.strip() and not req.image_path and not req.image_base64:
        raise HTTPException(status_code=400, detail="消息内容与图片不能同时为空")

    img_rel = req.image_path
    if img_rel:
        cand_img = (SETTINGS.images_dir / img_rel).resolve() if not Path(img_rel).is_absolute() else Path(img_rel).resolve()
        root_img = SETTINGS.images_dir.resolve()
        if ".." in Path(img_rel).parts or not cand_img.is_relative_to(root_img):
            raise HTTPException(status_code=400, detail="非法的图片路径")
        # P2：路径合法但文件不存在时立刻报 404，避免后续 AI 阶段才出现难懂报错
        if not cand_img.is_file():
            raise HTTPException(status_code=404, detail=f"图片文件不存在: {img_rel}")
        img_rel = cand_img.relative_to(root_img).as_posix()
    if not img_rel and req.image_base64:
        try:
            img_rel = _save_base64_image(req.image_base64)
        except Exception as err:
            raise HTTPException(status_code=400, detail=f"图片 Base64 解码失败: {err}") from err

    sid = req.session_id or "default"
    user_display = req.message.strip() or (
        "上传了一张题目截图" if req.image_intent == "problem" else "上传了一张手写草稿纸"
    )
    # P2：先把用户消息落盘（刷新页面不丢用户输入），再调用 LLM
    try:
        upsert_chat_session(sid, title_hint=user_display, active_problem_id=req.active_problem_id)
        append_chat_message(
            sid,
            "user",
            user_display,
            image_url=f"/data/images/{img_rel}" if img_rel else None,
        )
    except Exception:
        pass

    try:
        res = await handle_chat(
            session_id=sid,
            message=req.message,
            image_path=img_rel,
            image_intent=req.image_intent,
            active_problem_id=req.active_problem_id,
            active_step_id=req.active_step_id,
            recent_problem_ids=req.recent_problem_ids,
            blind_mode=req.blind_mode,
        )
        # 持久化完整对话记录，刷新页面不丢失（含板书题目信息以支持随时重新进入板书）
        board_prob = res.get("board_problem")
        board_prob_id = (board_prob or {}).get("id") or req.active_problem_id
        try:
            upsert_chat_session(sid, title_hint=user_display, active_problem_id=board_prob_id)
        except Exception:
            pass
        append_chat_message(
            sid,
            "assistant",
            res.get("reply") or "",
            meta_tag=res.get("meta_tag") or "",
            is_escape=bool(res.get("is_escape")),
            payload={
                "problems": res.get("problems") or [],
                "pdf_exports": res.get("pdf_exports") or [],
                "board_problem": board_prob,
            },
        )
        return res
    except FileNotFoundError as err:
        raise HTTPException(status_code=404, detail=str(err)) from err
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"AI 处理失败: {err}") from err


@app.post("/api/problems/{problem_id}/board")
async def api_problem_board(problem_id: str, req: BoardRequest | None = None) -> dict[str, Any]:
    prob = get_problem(problem_id, include_official=False)
    if not prob:
        raise HTTPException(status_code=404, detail=f"未找到题目: {problem_id}")
    try:
        res = await tool_build_board_skeleton(
            problem_id=problem_id,
            force_refresh=bool(req.force_refresh) if req else False,
        )
        if req and req.session_id and get_chat_session_messages(req.session_id):
            upsert_chat_session(req.session_id, active_problem_id=problem_id)
        return res
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"板书生成失败: {err}") from err


@app.post("/api/problems/{problem_id}/hint")
async def api_problem_hint(problem_id: str) -> dict[str, Any]:
    prob = get_problem(problem_id, include_official=False)
    if not prob:
        raise HTTPException(status_code=404, detail=f"未找到题目: {problem_id}")
    try:
        return await tool_build_board_hint(problem_id=problem_id)
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"破题引导生成失败: {err}") from err


@app.post("/api/attempts")
async def api_create_attempt(req: AttemptRequest) -> dict[str, Any]:
    prob = get_problem(req.problem_id, include_official=False)
    if not prob:
        raise HTTPException(status_code=404, detail=f"未找到题目: {req.problem_id}")
    try:
        res = tool_record_attempt(
            node_id=req.node_id or prob["node_id"],
            problem_id=req.problem_id,
            outcome=req.outcome,
            stuck_stage=req.stuck_stage,
            one_line_reason=req.one_line_reason,
            elapsed_seconds=req.elapsed_seconds,
            is_overtime=req.is_overtime,
        )
        snap = get_map_snapshot()
        return {
            **res,
            "red_count": snap["red_count"],
            "counts": snap["counts"],
        }
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err


@app.get("/api/map")
async def api_get_map() -> dict[str, Any]:
    snap = get_map_snapshot()
    all_notes = load_all_notes()

    # 按章节分组并附带静态二级结论详情
    chapters_out: list[dict[str, Any]] = []
    nodes_by_ch: dict[str, list[dict[str, Any]]] = {}
    for node in snap["nodes"]:
        attached_notes = [all_notes[nid] for nid in node["note_ids"] if nid in all_notes]
        enriched = {**node, "notes": attached_notes}
        nodes_by_ch.setdefault(node["chapter_id"], []).append(enriched)

    for ch_id, meta in CHAPTER_META.items():
        ch_nodes = nodes_by_ch.get(ch_id, [])
        if ch_nodes:
            chapters_out.append(
                {
                    "id": ch_id,
                    "num": meta["num"],
                    "name": meta["name"],
                    "nodes": ch_nodes,
                }
            )
    # 兜底其他未注册章节（含随讲题动态生长的新章节）
    for ch_id, ch_nodes in nodes_by_ch.items():
        if ch_id not in CHAPTER_META:
            ch_label = ch_nodes[0].get("chapter_label") or ch_id
            chapters_out.append({"id": ch_id, "num": ch_label, "name": "动态生长知识点", "nodes": ch_nodes})

    return {
        "counts": snap["counts"],
        "red_count": snap["red_count"],
        "chapters": chapters_out,
        "nodes": snap["nodes"],
        "whitelist_count": snap["whitelist_count"],
    }


@app.get("/api/notes/{note_id}")
async def api_get_note(note_id: str) -> dict[str, Any]:
    note = get_note_by_id(note_id)
    if not note:
        raise HTTPException(status_code=404, detail=f"未找到二级结论笔记: {note_id}")
    return note


# ============================================================
# 辅助支持接口
# ============================================================


@app.get("/api/problems/{problem_id}/official")
async def api_problem_official(problem_id: str) -> dict[str, Any]:
    """仅在用户主动点击「老师原版解析」时按需返回真值解析。"""
    prob = get_problem(problem_id, include_official=True)
    if not prob:
        raise HTTPException(status_code=404, detail=f"未找到题目: {problem_id}")
    return {
        "problem_id": problem_id,
        "source": prob["source"],
        "official_solution_md": prob["official_solution_md"],
    }


@app.post("/api/problems/{problem_id}/suggest-review")
async def api_suggest_review(problem_id: str, req: SuggestReviewRequest | None = None) -> dict[str, Any]:
    """板书底部 10 秒零摩擦入库：AI 顺手自动归因预填。"""
    prob = get_problem(problem_id, include_official=False)
    if not prob:
        raise HTTPException(status_code=404, detail=f"未找到题目: {problem_id}")
    return await suggest_review_for_problem(
        problem_id=problem_id,
        session_id=req.session_id if req else None,
    )


@app.post("/api/upload")
async def api_upload_image(file: UploadFile = File(...)) -> dict[str, Any]:
    orig_name = file.filename or "upload.png"
    ext = Path(orig_name).suffix.lower() or ".png"
    if ext not in _ALLOWED_EXT:
        raise HTTPException(status_code=400, detail=f"不支持的图片格式: {ext}")
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="图片大小不能超过 15 MB")
    filename = f"upload_{uuid.uuid4().hex[:12]}{ext}"
    dest = SETTINGS.sketches_dir / filename
    dest.write_bytes(data)
    rel = f"sketches/{filename}"
    return {
        "image_path": rel,
        "url": f"/data/images/{rel}",
        "filename": orig_name,
    }


@app.get("/api/exports")
async def api_list_exports() -> dict[str, Any]:
    return {"exports": list_exported_pdfs()}


def _resolve_export_pdf(filename: str) -> Path:
    if not filename.endswith(".pdf") or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="非法文件名")
    target = (SETTINGS.exports_dir / filename).resolve()
    root = SETTINGS.exports_dir.resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(status_code=404, detail="PDF 文件不存在")
    return target


@app.get("/api/exports/{filename}")
async def api_download_export(filename: str, inline: int = 0) -> FileResponse:
    from urllib.parse import quote

    target = _resolve_export_pdf(filename)
    disposition = "inline" if inline else "attachment"
    encoded = quote(filename)
    return FileResponse(
        path=str(target),
        media_type="application/pdf",
        headers={"Content-Disposition": f"{disposition}; filename*=UTF-8''{encoded}"},
    )


@app.post("/api/exports/{filename}/open")
async def api_open_export(filename: str) -> dict[str, Any]:
    target = _resolve_export_pdf(filename)
    try:
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return {"ok": True, "path": str(target)}
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"打开 PDF 失败: {err}") from err


@app.post("/api/exports/{filename}/reveal")
async def api_reveal_export(filename: str) -> dict[str, Any]:
    target = _resolve_export_pdf(filename)
    try:
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target.parent)])
        return {"ok": True, "path": str(target)}
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"定位 PDF 失败: {err}") from err


@app.get("/api/settings")
async def api_get_settings() -> dict[str, Any]:
    return get_public_settings()


@app.put("/api/settings")
async def api_update_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
    updated = save_runtime_settings(req.model_dump(exclude_unset=True))
    return {"ok": True, "settings": updated}


@app.post("/api/settings/models")
async def api_list_models(req: SettingsModelsRequest | None = None) -> dict[str, Any]:
    try:
        models = await llm_client.list_models(
            base_url=req.llm_base_url if req else None,
            api_key=req.llm_api_key if req else None,
        )
        return {"ok": True, "models": models}
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"获取模型列表失败: {err}") from err


@app.post("/api/settings/test")
async def api_test_settings(req: SettingsTestRequest | None = None) -> dict[str, Any]:
    try:
        return await llm_client.test_connection(
            base_url=req.llm_base_url if req else None,
            api_key=req.llm_api_key if req else None,
            model=req.llm_model if req else None,
        )
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"API 联通测试失败: {err}") from err


_UPLOAD_CHUNK_SIZE = 4 * 1024 * 1024
_IMPORT_JOBS: dict[str, dict[str, Any]] = {}


def _prune_old_import_jobs(keep: int = 20) -> None:
    if len(_IMPORT_JOBS) <= keep:
        return
    keys = sorted(_IMPORT_JOBS.keys(), key=lambda k: _IMPORT_JOBS[k].get("created_at", 0))
    for k in keys[:-keep]:
        if _IMPORT_JOBS[k].get("status") != "running":
            _IMPORT_JOBS.pop(k, None)


@app.post("/api/import/jobs")
async def api_create_import_job(
    file: UploadFile = File(...),
    kind: str = Form(default="textbook"),
    auto_extract: bool = Form(default=True),
    default_node_id: str = Form(default="auto"),
    auto_tag: bool = Form(default=True),
    pdf_mode: str = Form(default="auto"),
) -> dict[str, Any]:
    """后台异步多核全量导入任务（防止超大 PDF 上传/逐页 AI 解析触发前端请求超时）。"""
    import time

    if kind not in ("textbook", "problemset"):
        raise HTTPException(status_code=400, detail="非法的导入类型，仅支持 textbook | problemset")
    filename = file.filename or ("textbook.pdf" if kind == "textbook" else "problem_set.pdf")
    ext = Path(filename).suffix.lower()
    label = "教材" if kind == "textbook" else "套题"
    tmp_path = await _stream_upload_to_temp(file, ext, SETTINGS.max_import_mb, label)

    job_id = uuid.uuid4().hex[:12]
    job: dict[str, Any] = {
        "job_id": job_id,
        "kind": kind,
        "filename": filename,
        "status": "running",
        "created_at": time.time(),
        "progress": {
            "phase": "queued",
            "total_pages": 0,
            "rendered_pages": 0,
            "processed_pages": 0,
            "succeeded_pages": 0,
            "skipped_pages": 0,
            "failed_pages": 0,
            "success_rate": 0.0,
            "items_count": 0,
            "workers": 0,
            "concurrency": 0,
            "elapsed_s": 0.0,
            "eta_s": 0.0,
            "message": "任务已创建，正在准备多核引擎...",
        },
        "result": None,
        "error": None,
    }
    _IMPORT_JOBS[job_id] = job
    _prune_old_import_jobs()

    def _on_progress(stats: dict[str, Any]) -> None:
        job["progress"] = stats

    async def _runner() -> None:
        from backend.material_importer import import_problem_set_material, import_textbook_material

        try:
            if kind == "textbook":
                res = await import_textbook_material(
                    filename,
                    file_path=tmp_path,
                    auto_extract=auto_extract,
                    on_progress=_on_progress,
                )
            else:
                res = await import_problem_set_material(
                    filename,
                    file_path=tmp_path,
                    default_node_id=default_node_id,
                    auto_tag=auto_tag,
                    pdf_mode=pdf_mode,
                    on_progress=_on_progress,
                )
            job["status"] = "done"
            job["result"] = res
        except Exception as err:
            job["status"] = "error"
            job["error"] = str(err)
        finally:
            tmp_path.unlink(missing_ok=True)

    asyncio.create_task(_runner())
    return {"job_id": job_id, "status": "running", "filename": filename, "kind": kind}


@app.get("/api/import/jobs/{job_id}")
async def api_get_import_job(job_id: str) -> dict[str, Any]:
    job = _IMPORT_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="未找到对应导入任务")
    return job


async def _stream_upload_to_temp(file: UploadFile, suffix: str, max_mb: int, label: str) -> Path:
    """分块流式写入临时文件，支持超大 PDF 且避免整文件占用内存。"""
    max_bytes = max_mb * 1024 * 1024
    total = 0
    fd, raw_path = tempfile.mkstemp(prefix="yaoshu_import_", suffix=suffix or ".bin")
    tmp_path = Path(raw_path)
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=400,
                        detail=f"{label}文件不能超过 {max_mb} MB",
                    )
                out.write(chunk)
        if total == 0:
            raise HTTPException(status_code=400, detail="上传文件内容为空")
        return tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


@app.post("/api/import/textbook")
async def api_import_textbook(
    file: UploadFile = File(...),
    auto_extract: bool = Form(default=True),
) -> dict[str, Any]:
    from backend.material_importer import import_textbook_material

    filename = file.filename or "textbook.md"
    ext = Path(filename).suffix.lower()
    tmp_path = await _stream_upload_to_temp(file, ext, SETTINGS.max_import_mb, "教材")
    try:
        return await import_textbook_material(
            filename,
            file_path=tmp_path,
            auto_extract=auto_extract,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"教材导入失败: {err}") from err
    finally:
        tmp_path.unlink(missing_ok=True)


@app.post("/api/import/problem-set")
async def api_import_problem_set(
    file: UploadFile = File(...),
    default_node_id: str = Form(default="auto"),
    auto_tag: bool = Form(default=True),
    pdf_mode: str = Form(default="auto"),
) -> dict[str, Any]:
    from backend.material_importer import import_problem_set_material

    filename = file.filename or "problem_set.pdf"
    ext = Path(filename).suffix.lower()
    tmp_path = await _stream_upload_to_temp(file, ext, SETTINGS.max_import_mb, "套题")
    try:
        return await import_problem_set_material(
            filename,
            file_path=tmp_path,
            default_node_id=default_node_id,
            auto_tag=auto_tag,
            pdf_mode=pdf_mode,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"套题导入失败: {err}") from err
    finally:
        tmp_path.unlink(missing_ok=True)


@app.post("/api/attempts/reset")
async def api_reset_attempts() -> dict[str, Any]:
    backup_database(force=True)
    reset_attempts()
    snap = get_map_snapshot()
    return {"ok": True, "red_count": snap["red_count"], "counts": snap["counts"]}


@app.get("/api/sessions")
async def api_list_sessions() -> dict[str, Any]:
    return {"sessions": list_chat_sessions(limit=50)}


@app.get("/api/sessions/{session_id}")
async def api_get_session(session_id: str) -> dict[str, Any]:
    data = get_chat_session_messages(session_id)
    if not data:
        raise HTTPException(status_code=404, detail="对话不存在")
    return data


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(session_id: str) -> dict[str, Any]:
    deleted = delete_chat_session(session_id)
    return {"ok": deleted, "session_id": session_id}


@app.post("/api/backup")
async def api_backup() -> dict[str, Any]:
    dest = backup_database(force=True)
    return {"backup_path": str(dest) if dest else None}


@app.get("/api/nodes")
async def api_list_nodes() -> dict[str, Any]:
    return {"nodes": list_nodes()}


@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    snap = get_map_snapshot(include_empty=True)
    total_probs = sum(n["total_problem_count"] for n in snap["nodes"])
    rt = get_public_settings()
    return {
        "status": "ok",
        "model": rt["llm_model"],
        "llm_base_url": rt["llm_base_url"],
        "nodes_count": len(list_nodes()),
        "problems_count": total_probs,
        "notes_count": len(load_all_notes()),
        "whitelist_count": len(get_whitelist()),
        "red_count": snap["red_count"],
    }


# 静态资源托管（先挂 /data/images，再挂前端 /）
SETTINGS.ensure_dirs()
app.mount("/data/images", StaticFiles(directory=str(SETTINGS.images_dir)), name="data-images")

if SETTINGS.frontend_dir.exists():
    app.mount("/vendor", StaticFiles(directory=str(SETTINGS.frontend_dir / "vendor")), name="vendor")

    _NO_CACHE_HEADERS = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    }

    @app.get("/")
    async def serve_index() -> FileResponse:
        return FileResponse(str(SETTINGS.frontend_dir / "index.html"), headers=_NO_CACHE_HEADERS)

    @app.get("/{asset_name}")
    async def serve_frontend_asset(asset_name: str) -> FileResponse:
        root = SETTINGS.frontend_dir.resolve()
        candidate = (root / asset_name).resolve()
        if candidate.is_file() and candidate.is_relative_to(root):
            return FileResponse(str(candidate), headers=_NO_CACHE_HEADERS)
        raise HTTPException(status_code=404, detail="Not Found")
