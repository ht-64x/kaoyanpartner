from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from backend.config import SETTINGS
from backend.db import (
    add_chat_turn,
    backup_database,
    delete_attempts,
    delete_chat_session,
    delete_knowledge_node,
    delete_other_chat_sessions,
    delete_problem,
    ensure_knowledge_node,
    get_conn,
    get_effective_attempted_problem_ids,
    get_global_turns,
    get_map_snapshot,
    get_node,
    get_problem,
    get_problem_turns,
    get_recent_session_turns,
    get_step_stuck_round,
    get_step_turns,
    get_user_memory_summary,
    get_whitelist,
    insert_problem,
    list_chat_sessions,
    list_nodes,
    query_eligible_problems,
    record_attempt_log,
    rename_chat_session,
    save_problem_hint,
    save_problem_skeleton,
    update_knowledge_node,
    update_problem,
    update_whitelist_tags,
)
from backend.llm_client import encode_image_to_data_url, llm_client
from backend.notes_loader import (
    assemble_notes_for_problem,
    delete_note,
    get_note_by_id,
    get_notes_index,
    load_all_notes,
    search_notes_index,
    upsert_note,
)
from backend.pdf_exporter import export_problems_to_pdf, list_exported_pdfs
from backend.prompts import (
    PROMPT_ISOMORPHIC,
    PROMPT_MODE_HINT,
    PROMPT_MODE_QA_ESCAPE,
    PROMPT_MODE_QA_GUIDE,
    PROMPT_MODE_SKELETON,
    PROMPT_SKETCH_ANALYZE,
    STUCK_STAGE_OPTIONS,
    build_agent_system_prompt,
    build_auto_attribution_prompt,
    build_custom_problem_ingest_prompt,
    build_xml_context,
    prepend_persona,
)
from backend.user_settings import VALID_REASONING_EFFORTS, get_runtime_settings, save_runtime_settings

ESCAPE_KEYWORD_RE = re.compile(r"直接讲|不会|跳过|算了|给答案|直接说|告诉我答案")
STUCK_KEYWORD_RE = re.compile(r"卡住|不懂|没看懂|不明白|还是不会|糊涂|有点懵|怎么来的|为什么")

MAX_REACT_STEPS = 6


# ============================================================
# Pydantic 输出校验模型
# ============================================================


class HintSchema(BaseModel):
    signal: str
    method: str
    question: str


class MatchedConclusionSchema(BaseModel):
    note_id: str
    title: str


class SkeletonStepSchema(BaseModel):
    step_id: str
    title: str
    goal: str
    key_formula: str
    basis: str


class SkeletonSchema(BaseModel):
    matched_conclusions: list[MatchedConclusionSchema] = Field(default_factory=list)
    steps: list[SkeletonStepSchema] = Field(min_length=2, max_length=10)


class IsomorphicSchema(BaseModel):
    stem_md: str
    official_solution_md: str
    verification: str = ""


class CustomProblemIngestSchema(BaseModel):
    stem_md: str
    official_solution_md: str
    node_id: str
    node_name: str = ""
    chapter_id: str = "ch-ext"
    chapter_label: str = "专题拓展"
    prereq_tags: list[str] = Field(default_factory=list)
    note_ids: list[str] = Field(default_factory=list)


class AttributionSchema(BaseModel):
    node_id: str
    stuck_stage: str
    one_line_reason: str


# ============================================================
# 内部核心工具实现
# ============================================================


def _sanitize_problem_for_client(problem: dict[str, Any], blind_mode: bool = False) -> dict[str, Any]:
    """确保 official_solution_md 绝不随普通题目/板书接口泄露到前端。"""
    node = get_node(problem["node_id"])
    return {
        "id": problem["id"],
        "source": "混编练习题" if blind_mode else problem["source"],
        "node_id": problem["node_id"],
        "node_name": "" if blind_mode else (node["name"] if node else problem["node_id"]),
        "prereq_tags": [] if blind_mode else problem["prereq_tags"],
        "note_ids": [] if blind_mode else problem["note_ids"],
        "stem_md": problem["stem_md"],
        "stem_image": problem.get("stem_image"),
        "is_isomorphic": bool(problem.get("is_isomorphic")),
        "parent_problem_id": problem.get("parent_problem_id"),
        "blind_mode": blind_mode,
    }


def _resolve_problem_image_abs(stem_image: str | None) -> Path | None:
    """严格限定仅读取 data/images/ 目录内的图片，防止路径穿越读取任意本机文件。"""
    if not stem_image:
        return None
    raw = str(stem_image).strip()
    if not raw or ".." in Path(raw).parts:
        return None
    root = SETTINGS.images_dir.resolve()
    p = Path(raw)
    cand = p.resolve() if p.is_absolute() else (root / raw).resolve()
    try:
        if not cand.is_relative_to(root):
            return None
    except ValueError:
        return None
    return cand if cand.is_file() else None


async def tool_generate_isomorphic_problem(template_problem_id: str) -> dict[str, Any]:
    """基于原题与官方解析生成同构微调题并写入 SQLite (is_isomorphic=1)。"""
    tpl = get_problem(template_problem_id, include_official=True)
    if not tpl:
        raise ValueError(f"找不到同构模板题: {template_problem_id}")

    notes_md, _ = assemble_notes_for_problem(tpl["prereq_tags"], tpl["note_ids"], problem_stem=tpl["stem_md"])
    user_mem = get_user_memory_summary(tpl["node_id"])
    xml_ctx = build_xml_context(
        problem=tpl["stem_md"],
        official_solution=tpl["official_solution_md"],
        teacher_notes_md=notes_md,
        user_memory=user_mem,
        user_state="请生成 1 道与原题完全同构（解法模型相同、参数或等价函数微调）的新题，并验算答案。",
    )

    gen: IsomorphicSchema = await llm_client.chat_json(
        [
            {"role": "system", "content": PROMPT_ISOMORPHIC},
            {"role": "user", "content": xml_ctx},
        ],
        validator=IsomorphicSchema,
        retries=2,
        temperature=0.35,
    )

    new_id = f"{tpl['id']}-iso-{int(time.time()) % 100000}-{uuid.uuid4().hex[:3]}"
    new_prob = {
        "id": new_id,
        "source": f"AI 同构微调（基于 {tpl['source']}）",
        "node_id": tpl["node_id"],
        "prereq_tags": tpl["prereq_tags"],
        "note_ids": tpl["note_ids"],
        "stem_md": gen.stem_md.strip(),
        "stem_image": None,
        "official_solution_md": gen.official_solution_md.strip(),
        "is_isomorphic": True,
        "parent_problem_id": tpl["id"],
    }
    insert_problem(new_prob)
    return new_prob


async def tool_draw_problems(
    topic: str | None = None,
    node_id: str | None = None,
    count: int = 2,
    blind_mode: bool = False,
    weak_focus: bool = False,
) -> dict[str, Any]:
    """严格按 learned_whitelist 过滤抽题；若目标节点未做原题余量 <= 1，自动触发同构微调补题。"""
    count = max(1, min(6, int(count or 2)))
    query_res = query_eligible_problems(
        topic=topic,
        node_id=node_id,
        count=count,
        weak_focus=weak_focus,
    )
    picked = list(query_res["problems"])
    blocked_tags = query_res["blocked_missing_tags"]
    iso_generated: list[dict[str, Any]] = []

    need_iso = False
    iso_template_id: str | None = None
    if node_id and query_res["unseen_eligible_by_node"].get(node_id, 0) <= 1:
        need_iso = True
        iso_template_id = query_res["candidate_template_id"]
    elif len(picked) < count and query_res["candidate_template_id"]:
        need_iso = True
        iso_template_id = query_res["candidate_template_id"]
    elif weak_focus and picked:
        snap = {n["id"]: n for n in get_map_snapshot()["nodes"]}
        for p in picked:
            info = snap.get(p["node_id"])
            if info and info["needs_isomorphic"] and info["unseen_eligible_count"] <= 1 and not p["is_isomorphic"]:
                need_iso = True
                iso_template_id = p["id"]
                break

    if need_iso and iso_template_id:
        try:
            iso_prob = await tool_generate_isomorphic_problem(iso_template_id)
            iso_generated.append(iso_prob)
            if len(picked) < count:
                picked.append(iso_prob)
            elif len(picked) >= 2:
                picked[-1] = iso_prob
            else:
                picked.append(iso_prob)
        except Exception as err:
            print(f"[WARN] 同构微调补题失败: {err}")

    return {
        "problems": [_sanitize_problem_for_client(p, blind_mode=blind_mode) for p in picked],
        "blind_mode": blind_mode,
        "blocked_missing_tags": blocked_tags,
        "iso_generated_count": len(iso_generated),
        "unseen_eligible_by_node": query_res["unseen_eligible_by_node"],
    }


async def tool_export_pdf_worksheet(
    *,
    title: str | None = None,
    topic: str | None = None,
    node_ids: list[str] | None = None,
    problem_ids: list[str] | None = None,
    count: int = 6,
    style: str = "worksheet",
    blind_mode: bool = False,
    weak_focus: bool = False,
    include_notes: bool = True,
    include_answers: bool = True,
    workspace_mm: int = 52,
) -> dict[str, Any]:
    """
    基于题库与用户要求组卷并导出可打印 A4 PDF（离线 KaTeX + 本机 Edge 无头打印）。
    """
    count = max(1, min(20, int(count or 6)))
    norm_style = style if style in ("worksheet", "handout", "blind_test") else "worksheet"
    is_blind = bool(blind_mode or norm_style == "blind_test")

    selected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    blocked_tags: list[str] = []

    def _add_full(pid: str) -> None:
        if pid in seen_ids:
            return
        full = get_problem(pid, include_official=True)
        if full:
            selected.append(full)
            seen_ids.add(pid)

    # 1. 显式指定的题 ID
    if problem_ids:
        for pid in problem_ids:
            _add_full(pid)

    # 2. 按多个 node_id 抽题
    if node_ids and len(selected) < count:
        per_node = max(1, (count - len(selected) + len(node_ids) - 1) // len(node_ids))
        for nid in node_ids:
            q = query_eligible_problems(node_id=nid, count=per_node, weak_focus=weak_focus)
            blocked_tags.extend(q["blocked_missing_tags"])
            for p in q["problems"]:
                if len(selected) < count:
                    _add_full(p["id"])

    # 3. 按主题 / 薄弱优先补足数量
    if len(selected) < count and (not problem_ids or topic or weak_focus):
        q = query_eligible_problems(
            topic=topic,
            count=count + len(seen_ids),
            weak_focus=weak_focus,
        )
        blocked_tags.extend(q["blocked_missing_tags"])
        for p in q["problems"]:
            if len(selected) >= count:
                break
            _add_full(p["id"])

        # 若仍不足，且有同构模板题，自动补 1 道同构微调题
        if len(selected) < count and q["candidate_template_id"]:
            try:
                iso_prob = await tool_generate_isomorphic_problem(q["candidate_template_id"])
                _add_full(iso_prob["id"])
            except Exception as err:
                print(f"[WARN] PDF 补同构题失败: {err}")

    if not selected:
        missing_unique = sorted(set(blocked_tags))
        return {
            "ok": False,
            "error": "未筛选到符合已学白名单的题目",
            "blocked_missing_tags": missing_unique,
        }

    doc_title = (title or "").strip()
    if not doc_title:
        if is_blind:
            doc_title = "考研数学 · 无标签混编小测"
        elif weak_focus:
            doc_title = "考研数学 · 薄弱错点定向突破卷"
        elif topic:
            doc_title = f"考研数学 · {topic} 专项练习"
        elif norm_style == "handout":
            doc_title = "考研数学 · 专题讲义与练习"
        else:
            doc_title = "考研数学 · 定制练习卷"

    pdf_meta = await asyncio.to_thread(
        export_problems_to_pdf,
        selected,
        title=doc_title,
        style=norm_style,
        blind_mode=is_blind,
        include_notes=include_notes,
        include_answers=include_answers,
        workspace_mm=max(24, min(100, int(workspace_mm or 52))),
    )

    return {
        "ok": True,
        "pdf": pdf_meta,
        "problem_ids": [p["id"] for p in selected],
        "blocked_missing_tags": sorted(set(blocked_tags)),
    }


def tool_get_map_status(filter_bucket: str | None = None) -> dict[str, Any]:
    """查询实时错点地图全部统计、节点健康度、近 5 次轨迹与高频死因。"""
    snap = get_map_snapshot()
    nodes = snap["nodes"]
    if filter_bucket in ("red", "amber", "green", "cold"):
        nodes = [n for n in nodes if n["health"]["bucket"] == filter_bucket]

    summary_nodes = [
        {
            "id": n["id"],
            "name": n["name"],
            "chapter": n["chapter_label"],
            "status": n["health"]["status_text"],
            "bucket": n["health"]["bucket"],
            "display_pct": n["health"]["display_pct"],
            "recent": n["health"]["recent"],
            "stuck_stage": n["health"]["stuck_stage"],
            "death_cause": n["health"]["death_cause"],
            "unseen_eligible_count": n["unseen_eligible_count"],
            "needs_isomorphic": n["needs_isomorphic"],
            "blocked_by_tags": n["blocked_by_tags"],
        }
        for n in nodes
    ]
    return {
        "counts": snap["counts"],
        "red_count": snap["red_count"],
        "whitelist_count": snap["whitelist_count"],
        "nodes": summary_nodes,
    }


def tool_search_problems(
    keyword: str | None = None,
    node_id: str | None = None,
    only_unseen: bool = False,
    limit: int = 10,
    ignore_whitelist: bool = False,
) -> dict[str, Any]:
    """检索题库（默认遵守白名单，不泄露官方解析）。ignore_whitelist 仅在用户明确要求跨全书搜索时开启。"""
    limit = max(1, min(20, int(limit or 10)))
    q = query_eligible_problems(
        topic=keyword,
        node_id=node_id,
        count=40,
        ignore_whitelist=bool(ignore_whitelist),
    )
    attempted_ids = get_effective_attempted_problem_ids()
    items = q["problems"]
    if only_unseen:
        items = [p for p in items if p["id"] not in attempted_ids]

    return {
        "problems": [
            {
                "id": p["id"],
                "source": p["source"],
                "node_id": p["node_id"],
                "prereq_tags": p["prereq_tags"],
                "is_isomorphic": p["is_isomorphic"],
                "seen": p["id"] in attempted_ids,
                "stem_md": p["stem_md"],
            }
            for p in items[:limit]
        ],
        "blocked_missing_tags": q["blocked_missing_tags"],
        "blocked_count": q.get("blocked_count", 0),
        "total_eligible": q.get("all_eligible_count", 0),
    }


def tool_lookup_notes(query: str | None = None, note_id: str | None = None) -> dict[str, Any]:
    """基于倒排索引按需检索二级结论：按 query 返回轻量索引列表；按 note_id 返回完整公式正文。"""
    if note_id:
        note = get_note_by_id(note_id)
        return {"notes": [note] if note else [], "mode": "detail"}
    idx = get_notes_index()
    hits = search_notes_index(query=query, limit=8, include_body=False)
    return {
        "mode": "index",
        "total_notes": len(idx.notes_by_id),
        "notes": hits,
        "hint": "以上为轻量索引，需要具体公式/反例时请携带 note_id 再次调用 lookup_notes 读取正文。",
    }


async def tool_build_board_hint(problem_id: str, force_refresh: bool = False) -> dict[str, Any]:
    """触发 MODE_HINT（硬锁 3 行破题引导，不剧透答案）。"""
    prob = get_problem(problem_id, include_official=True)
    if not prob:
        raise ValueError(f"未找到题目: {problem_id}")

    if prob.get("hint_json") and not force_refresh:
        cached = json.loads(prob["hint_json"])
        return {"problem_id": problem_id, "hint": cached, "cached": True}

    notes_md, _ = assemble_notes_for_problem(prob["prereq_tags"], prob["note_ids"], problem_stem=prob["stem_md"])
    user_mem = get_user_memory_summary(prob["node_id"])
    xml_ctx = build_xml_context(
        problem=prob["stem_md"],
        official_solution=prob["official_solution_md"],
        teacher_notes_md=notes_md,
        user_memory=user_mem,
        user_state="用户点击了【破题 3 行引导】，请严格不剧透答案与后续步骤。",
    )

    persona = get_runtime_settings().get("persona_prompt", "")
    hint: HintSchema = await llm_client.chat_json(
        [
            {"role": "system", "content": prepend_persona(PROMPT_MODE_HINT, persona)},
            {"role": "user", "content": xml_ctx},
        ],
        validator=HintSchema,
        retries=2,
        temperature=0.15,
        max_tokens=900,
        reasoning_effort_override="low",
    )
    hint_dict = hint.model_dump()
    save_problem_hint(problem_id, hint_dict)
    return {"problem_id": problem_id, "hint": hint_dict, "cached": False}


async def _ingest_custom_problem(text: str, image_path: str | None = None, source: str = "你发送的题目") -> dict[str, Any]:
    """把用户直接粘贴/截图发送的新题解析并写入 problems 表（含后台真值）。"""
    fixed_nodes = list_nodes()
    notes_list = list(load_all_notes().values())
    sys_prompt = build_custom_problem_ingest_prompt(fixed_nodes, notes_list)

    valid_image_path: str | None = None
    user_content: str | list[dict[str, Any]]
    if image_path:
        abs_img = _resolve_problem_image_abs(image_path)
        if abs_img:
            valid_image_path = image_path
            data_url = encode_image_to_data_url(abs_img)
            user_content = [
                {"type": "text", "text": f"用户输入说明：{text or '请识别图中数学题目并完成录入求解'}"},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]
        else:
            user_content = text or "题目内容为空"
    else:
        user_content = text

    ingested: CustomProblemIngestSchema = await llm_client.chat_json(
        [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_content},
        ],
        validator=CustomProblemIngestSchema,
        retries=2,
        temperature=0.1,
        max_tokens=1600,
    )

    valid_nodes = {n["id"] for n in fixed_nodes}
    valid_notes = {n["id"] for n in notes_list}
    note_ids = [nid for nid in ingested.note_ids if nid in valid_notes]
    if ingested.node_id in valid_nodes:
        node_id = ingested.node_id
    elif ingested.node_name.strip():
        created = ensure_knowledge_node(
            ingested.node_id,
            ingested.node_name.strip(),
            chapter_id=ingested.chapter_id or "ch-ext",
            chapter_label=ingested.chapter_label or "专题拓展",
            note_ids=note_ids,
            prereq_tags=ingested.prereq_tags or [],
        )
        node_id = created["id"]
    else:
        node_id = fixed_nodes[0]["id"]

    prob_id = f"custom-{int(time.time()) % 1000000}-{uuid.uuid4().hex[:4]}"
    prob = {
        "id": prob_id,
        "source": source or "你发送的题目",
        "node_id": node_id,
        "prereq_tags": ingested.prereq_tags or ["自定义题目"],
        "note_ids": note_ids,
        "stem_md": ingested.stem_md.strip(),
        "stem_image": valid_image_path,
        "official_solution_md": ingested.official_solution_md.strip(),
        "is_isomorphic": False,
        "parent_problem_id": None,
    }
    insert_problem(prob)
    return get_problem(prob_id, include_official=True) or prob


async def tool_build_board_skeleton(
    problem_id: str | None = None,
    problem_text: str | None = None,
    image_path: str | None = None,
    force_refresh: bool = False,
    user_instruction: str | None = None,
) -> dict[str, Any]:
    """获取或生成 MODE_SKELETON 结构化详细板书（库内题命中 skeleton_json 缓存；重构时 force_refresh=True）。"""
    prob: dict[str, Any] | None = None
    if problem_id:
        prob = get_problem(problem_id, include_official=True)
    if prob is None:
        if not problem_text and not image_path:
            raise ValueError("build_board_skeleton 需要提供 problem_id 或 problem_text / image_path")
        prob = await _ingest_custom_problem(problem_text or "", image_path=image_path)

    notes_md, matched_notes_all = assemble_notes_for_problem(
        prob["prereq_tags"], prob["note_ids"], problem_stem=prob["stem_md"]
    )
    notes_index = load_all_notes()

    cached = False
    if prob.get("skeleton_json") and not force_refresh and not user_instruction:
        skeleton_dict = json.loads(prob["skeleton_json"])
        cached = True
    else:
        user_mem = get_user_memory_summary(prob["node_id"])
        extra_req = (user_instruction or "").strip()
        state_msg = "请根据本题实际复杂度自适应拆分 3~8 步（复杂题不要硬压成 3 步），每步写清中间代数变形与推导依据。"
        if extra_req:
            state_msg += f"\n用户重构板书的具体要求：{extra_req}"
        xml_ctx = build_xml_context(
            problem=prob["stem_md"],
            official_solution=prob["official_solution_md"],
            teacher_notes_md=notes_md,
            user_memory=user_mem,
            user_state=state_msg,
        )
        skel: SkeletonSchema = await llm_client.chat_json(
            [
                {"role": "system", "content": PROMPT_MODE_SKELETON},
                {"role": "user", "content": xml_ctx},
            ],
            validator=SkeletonSchema,
            retries=2,
            temperature=0.15,
            max_tokens=4096,
            reasoning_effort_override="low",
        )
        skeleton_dict = skel.model_dump()
        save_problem_skeleton(prob["id"], skeleton_dict)

    conclusion_summaries: list[dict[str, str]] = []
    seen_note_ids: set[str] = set()
    for item in skeleton_dict.get("matched_conclusions", []):
        nid = item.get("note_id", "")
        if nid in notes_index and nid not in seen_note_ids:
            conclusion_summaries.append({"id": nid, "title": notes_index[nid]["title"]})
            seen_note_ids.add(nid)
    for n in matched_notes_all:
        if n["id"] not in seen_note_ids:
            conclusion_summaries.append({"id": n["id"], "title": n["title"]})
            seen_note_ids.add(n["id"])

    return {
        "problem": _sanitize_problem_for_client(prob, blind_mode=False),
        "skeleton": skeleton_dict,
        "matched_notes": conclusion_summaries,
        "cached": cached,
    }


async def tool_step_qa(
    session_id: str,
    problem_id: str,
    step_id: str,
    user_message: str,
) -> dict[str, Any]:
    """局部追问手术刀态 + 单题单步上下文隔离 + 2 轮逃生阀强制退避。"""
    prob = get_problem(problem_id, include_official=True)
    if not prob:
        raise ValueError(f"未找到题目: {problem_id}")

    if not prob.get("skeleton_json"):
        await tool_build_board_skeleton(problem_id=problem_id)
        prob = get_problem(problem_id, include_official=True) or prob

    skeleton = json.loads(prob["skeleton_json"]) if prob.get("skeleton_json") else {"steps": []}
    steps = skeleton.get("steps", [])
    matched_idx = next((i for i, s in enumerate(steps) if s.get("step_id") == step_id), None)
    stale_step_note = ""
    if matched_idx is None:
        step_idx = 0
        if steps:
            stale_step_note = f"\n（注：原聚焦步骤 {step_id} 已随板书更新失效，已自动切回最新板书 Step 1）"
            step_id = steps[0].get("step_id") or step_id
    else:
        step_idx = matched_idx
    step = steps[step_idx] if steps else {"step_id": step_id, "title": "当前步骤", "goal": "", "key_formula": "", "basis": "常规变形"}

    prev_stuck_round = get_step_stuck_round(session_id, problem_id, step_id)
    force_escape = bool(ESCAPE_KEYWORD_RE.search(user_message or ""))
    looks_stuck = bool(STUCK_KEYWORD_RE.search(user_message or ""))

    if force_escape or prev_stuck_round >= 2 or (looks_stuck and prev_stuck_round >= 1):
        is_escape = True
        next_round = max(2, prev_stuck_round + (1 if looks_stuck or force_escape else 0))
    else:
        is_escape = False
        next_round = prev_stuck_round + 1 if looks_stuck else prev_stuck_round

    step_turns = get_step_turns(session_id, problem_id, step_id, limit=6)
    notes_md, _ = assemble_notes_for_problem(prob["prereq_tags"], prob["note_ids"], problem_stem=prob["stem_md"])
    user_mem = get_user_memory_summary(prob["node_id"])

    step_desc = (
        f"当前聚焦步骤：Step {step_idx + 1} ({step.get('step_id')}) · {step.get('title')}\n"
        f"本步目标：{step.get('goal')}\n"
        f"本步关键公式：{step.get('key_formula')}\n"
        f"方法依据：{step.get('basis')}\n"
        f"该步累计卡壳轮次：{next_round}（>=2 已触发逃生阀）\n"
        f"学生本轮追问：{user_message}{stale_step_note}"
    )

    xml_ctx = build_xml_context(
        problem=prob["stem_md"],
        official_solution=prob["official_solution_md"],
        teacher_notes_md=notes_md,
        user_memory=user_mem,
        user_state=step_desc,
    )

    persona = get_runtime_settings().get("persona_prompt", "")
    system_prompt = prepend_persona(PROMPT_MODE_QA_ESCAPE if is_escape else PROMPT_MODE_QA_GUIDE, persona)
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for t in step_turns:
        messages.append({"role": t["role"], "content": t["content"]})
    messages.append({"role": "user", "content": xml_ctx})

    reply = await llm_client.chat(messages, temperature=0.2, max_tokens=450)

    add_chat_turn(
        session_id,
        "user",
        user_message,
        problem_id=problem_id,
        step_id=step_id,
        stuck_round=next_round,
    )
    add_chat_turn(
        session_id,
        "assistant",
        reply,
        problem_id=problem_id,
        step_id=step_id,
        stuck_round=next_round,
    )

    meta_tag = (
        f"Step {step_idx + 1} · 逃生阀已触发"
        if is_escape
        else (f"Step {step_idx + 1} · 微引导 ({min(next_round, 2)}/2)" if next_round > 0 else f"聚焦 Step {step_idx + 1}")
    )
    return {
        "reply": reply,
        "meta_tag": meta_tag,
        "is_escape": is_escape,
        "stuck_round": next_round,
        "step_id": step.get("step_id"),
        "step_index": step_idx + 1,
    }


async def tool_analyze_sketch(
    session_id: str,
    problem_id: str | None,
    step_id: str | None,
    image_path: str,
    note: str = "",
) -> dict[str, Any]:
    """手写草稿纸多模态三段协议识读（【定位】/【病因】/【微推】）。"""
    abs_img = _resolve_problem_image_abs(image_path)
    if not abs_img:
        raise FileNotFoundError(f"找不到上传图片: {image_path}")
    data_url = encode_image_to_data_url(abs_img)

    if problem_id:
        prob = get_problem(problem_id, include_official=True)
        if prob:
            notes_md, _ = assemble_notes_for_problem(prob["prereq_tags"], prob["note_ids"], problem_stem=prob["stem_md"])
            user_mem = get_user_memory_summary(prob["node_id"])
            xml_ctx = build_xml_context(
                problem=prob["stem_md"],
                official_solution=prob["official_solution_md"],
                teacher_notes_md=notes_md,
                user_memory=user_mem,
                user_state=f"当前步骤：{step_id or '未指定'}\n学生附言：{note or '请帮我定位草稿纸上错在哪一行'}",
            )
        else:
            xml_ctx = f"<user_state>学生附言：{note or '请帮我定位图中草稿纸推导错误'}</user_state>"
    else:
        sketch_notes_md = assemble_notes_for_problem([], [], problem_stem=note)[0] if note else ""
        xml_ctx = build_xml_context(
            problem="（题目内容位于手写草稿纸图片中）",
            official_solution="（无预设官方解析，请先自行严谨验算图中每一步推导）",
            teacher_notes_md=sketch_notes_md or "（未绑定具体章节，请直接按图中手写步骤严谨定位错误）",
            user_memory="用户正在独立草稿推导，请直击错误行。",
            user_state=f"学生附言：{note or '请帮我定位草稿纸上错在哪一行'}",
        )

    persona = get_runtime_settings().get("persona_prompt", "")
    reply = await llm_client.chat(
        [
            {"role": "system", "content": prepend_persona(PROMPT_SKETCH_ANALYZE, persona)},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": xml_ctx},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ],
        temperature=0.15,
        max_tokens=500,
    )

    add_chat_turn(
        session_id,
        "user",
        note or "上传了一张手写草稿纸，请帮我纠错",
        problem_id=problem_id,
        step_id=step_id,
        image_path=image_path,
    )
    add_chat_turn(
        session_id,
        "assistant",
        reply,
        problem_id=problem_id,
        step_id=step_id,
    )

    return {
        "reply": reply,
        "meta_tag": "手写草稿纸识读",
        "is_escape": False,
    }


def tool_record_attempt(
    node_id: str | None,
    problem_id: str,
    outcome: str,
    stuck_stage: str | None = None,
    one_line_reason: str | None = None,
    elapsed_seconds: int | None = None,
    is_overtime: bool = False,
) -> dict[str, Any]:
    """零摩擦归因入库（含纯粗心拦截与新知识点自动生长）。"""
    prob = get_problem(problem_id, include_official=False)
    if not prob:
        raise ValueError(f"未找到题目: {problem_id}")
    resolved_node = node_id or prob["node_id"]
    if resolved_node and not get_node(resolved_node):
        created = ensure_knowledge_node(
            resolved_node,
            resolved_node,
            chapter_id="ch-ext",
            chapter_label="专题拓展",
        )
        resolved_node = created["id"]
    rec = record_attempt_log(
        problem_id=problem_id,
        node_id=resolved_node,
        outcome=outcome,
        stuck_stage=stuck_stage,
        one_line_reason=one_line_reason,
        elapsed_seconds=elapsed_seconds,
        is_overtime=is_overtime,
    )
    snap = get_map_snapshot()
    return {**rec, "red_count": snap["red_count"], "counts": snap["counts"]}


def tool_update_whitelist(
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
) -> dict[str, Any]:
    """自然语言更新个人已学白名单。"""
    return update_whitelist_tags(add_tags=add_tags, remove_tags=remove_tags)


async def suggest_review_for_problem(problem_id: str, session_id: str | None = None) -> dict[str, Any]:
    """AI 顺手自动归因：预填固定 node_id / stuck_stage / one_line_reason。"""
    prob = get_problem(problem_id, include_official=True)
    if not prob:
        raise ValueError(f"未找到题目: {problem_id}")

    fixed_nodes = list_nodes()
    turns = get_problem_turns(session_id, problem_id, limit=10) if session_id else []
    dialogue_text = "\n".join(f"{t['role']}: {t['content']}" for t in turns) or "（无追问记录，仅结合原题与常见易错点预填）"

    prompt_input = (
        f"<problem>\n{prob['stem_md']}\n</problem>\n"
        f"<official_solution>\n{prob['official_solution_md']}\n</official_solution>\n"
        f"<dialogue>\n{dialogue_text}\n</dialogue>"
    )
    try:
        res: AttributionSchema = await llm_client.chat_json(
            [
                {"role": "system", "content": build_auto_attribution_prompt(fixed_nodes)},
                {"role": "user", "content": prompt_input},
            ],
            validator=AttributionSchema,
            retries=1,
            temperature=0.1,
            max_tokens=300,
        )
        valid_nodes = {n["id"] for n in fixed_nodes}
        node_id = res.node_id if res.node_id in valid_nodes else prob["node_id"]
        stage = res.stuck_stage if res.stuck_stage in STUCK_STAGE_OPTIONS else "思路转化卡壳"
        reason = res.one_line_reason.strip()[:40]
    except Exception:
        node_id = prob["node_id"]
        stage = "思路转化卡壳"
        reason = "核心转化步骤卡壳，待巩固对应二级结论"

    return {
        "problem_id": problem_id,
        "node_id": node_id,
        "stuck_stage": stage,
        "one_line_reason": reason,
        "stuck_stage_options": list(STUCK_STAGE_OPTIONS),
    }


# ============================================================
# 11 个 Agent Tools 定义（ReAct 多步编排）
# ============================================================

AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "record_attempt",
            "description": "将某道题的做题结果/错题真实写入 SQLite 错点地图（ok=限时独立对, warn=看提示/超时做出, bad=卡壳/错题, careless=纯粗心拦截不扣分）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "problem_id": {"type": "string", "description": "题库题 ID；未指定时默认使用当前板书打开题"},
                    "node_id": {"type": "string", "description": "固定题型节点 ID；未指定时自动按题目归属节点"},
                    "outcome": {"type": "string", "enum": ["ok", "warn", "bad", "careless"]},
                    "stuck_stage": {"type": "string", "enum": list(STUCK_STAGE_OPTIONS)},
                    "one_line_reason": {"type": "string", "description": "一句话具体死因（<=30字）"},
                    "is_overtime": {"type": "boolean"},
                },
                "required": ["outcome"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draw_problems",
            "description": "从题库中严格按已学白名单抽题（支持按主题/节点/薄弱错点/无标签混编小测），余量<=1 自动补 AI 同构微调题。",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "知识点或主题关键词，如 泰勒、等价、变限积分、数列、中值定理"},
                    "node_id": {"type": "string", "description": "固定题型节点 ID"},
                    "count": {"type": "integer", "description": "抽题数量，1-6，默认 2"},
                    "blind_mode": {"type": "boolean", "description": "是否无标签混编盲测（隐藏来源与知识点标签）"},
                    "weak_focus": {"type": "boolean", "description": "是否按错点地图薄弱红榜优先抽题"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_pdf_worksheet",
            "description": "从题库按要求组卷并导出可打印的 A4 PDF 文件（离线 KaTeX 矢量公式 + 手写演算留白 + 可选课堂二级结论速览 + 可选独立分页答案解析）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "PDF 试卷/讲义标题"},
                    "topic": {"type": "string", "description": "主题关键词，如 泰勒、等价无穷小、变限积分"},
                    "node_ids": {"type": "array", "items": {"type": "string"}, "description": "指定要抽取的一个或多个固定题型节点 ID"},
                    "problem_ids": {"type": "array", "items": {"type": "string"}, "description": "直接导出指定的题 ID 列表（如刚才抽出的题）"},
                    "count": {"type": "integer", "description": "总题数，1-20，默认 6"},
                    "style": {"type": "string", "enum": ["worksheet", "handout", "blind_test"], "description": "worksheet=刷题练习卷, handout=含二级结论专题讲义, blind_test=无标签混编小测"},
                    "blind_mode": {"type": "boolean", "description": "是否隐藏题目来源与知识点标签"},
                    "weak_focus": {"type": "boolean", "description": "是否优先从薄弱错点节点抽题"},
                    "include_notes": {"type": "boolean", "description": "讲义模式是否附二级结论速览，默认 true"},
                    "include_answers": {"type": "boolean", "description": "是否在末尾独立分页附答案与老师原版解析，默认 true"},
                    "workspace_mm": {"type": "integer", "description": "每题留白高度(毫米)，默认 52"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_isomorphic_problem",
            "description": "基于当前板书题或指定模板题，生成 1 道核心解法相同但参数/等价函数微调的新题并入库。",
            "parameters": {
                "type": "object",
                "properties": {
                    "template_problem_id": {"type": "string", "description": "模板题 ID；不传则默认使用当前打开题"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_map_status",
            "description": "【只读查询】读取实时错点地图统计、各节点健康度、近 5 次实战轨迹与高频死因。注意：本工具不会写入错题，记录错题必须调用 record_attempt。",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter_bucket": {"type": "string", "enum": ["all", "red", "amber", "green", "cold"]},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_problems",
            "description": "按关键词或题型节点检索符合白名单的题库题目（返回 ID 与题干，不泄官方解析）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string"},
                    "node_id": {"type": "string"},
                    "only_unseen": {"type": "boolean"},
                    "limit": {"type": "integer"},
                    "ignore_whitelist": {
                        "type": "boolean",
                        "description": "仅在用户明确要求“跨全部已导入书目搜索/不看白名单”时传 true，否则必须留空",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_notes",
            "description": "基于轻量倒排索引按需检索二级结论笔记：传 query 仅返回轻量索引（id/标题/标签），需要完整公式/反例时再传 note_id 精准读取正文（避免一次注入全部笔记）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "note_id": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_board_skeleton",
            "description": "为题库已有题或新题生成/重构左栏分步交互式板书。若用户要求重构板书、写详细一点、多拆几步或补全中间变形，必须传 force_refresh=true 并填写 user_instruction。",
            "parameters": {
                "type": "object",
                "properties": {
                    "problem_id": {"type": "string", "description": "题库题 ID；留空且当前有打开的板书题时默认操作当前板书题"},
                    "problem_text": {"type": "string"},
                    "force_refresh": {"type": "boolean", "description": "是否强制忽略缓存重新生成并覆盖左侧板书"},
                    "user_instruction": {"type": "string", "description": "用户的具体重构要求（如写详细点、补齐中间代数变形、拆分更多步骤）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_whitelist",
            "description": "根据用户自然语言增删个人已学前置知识点白名单（防超纲过滤来源）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "add_tags": {"type": "array", "items": {"type": "string"}},
                    "remove_tags": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_custom_problem",
            "description": "将用户发来的新数学题解析求解并归类写入题库（返回新 problem_id，可接着调用 record_attempt 记为错题）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "stem_md": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["stem_md"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "backup_database",
            "description": "立即创建一份 SQLite 每日快照备份到 data/backups/。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_or_clear_attempts",
            "description": "清理/删除错题与做题记录（支持全清空重置错点地图、按节点清理、按题清理、删除最近 N 条或删除单条记录；全清空前自动备份数据库）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": ["all", "node", "problem", "attempt", "last"],
                        "description": "all=清空全部错题/做题记录, node=清空指定节点, problem=清空指定题, attempt=按 attempt_id 删除单条, last=删除最近 N 条",
                    },
                    "node_id": {"type": "string", "description": "scope=node 或 last 时可选的知识点节点 ID"},
                    "problem_id": {"type": "string", "description": "scope=problem 或 last 时可选的题 ID"},
                    "attempt_id": {"type": "integer", "description": "scope=attempt 时的记录 ID"},
                    "outcome": {
                        "type": "string",
                        "enum": ["ok", "warn", "bad", "careless"],
                        "description": "可选：只清理指定结果类型（例如仅清 bad 错题或仅清 careless）",
                    },
                    "last_n": {"type": "integer", "description": "scope=last 时删除最近几条，默认 1"},
                },
                "required": ["scope"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_knowledge_nodes",
            "description": "新增、重命名或删除错点地图中的知识点节点。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create", "rename", "delete"]},
                    "node_id": {"type": "string", "description": "节点 ID（create 时可为英文短 slug）"},
                    "name": {"type": "string", "description": "节点中文名称"},
                    "chapter_id": {"type": "string", "description": "章节 ID，如 ch01 / ch04 / ch-ext"},
                    "chapter_label": {"type": "string", "description": "章节标签，如 第 4 章 / 线性代数"},
                    "reassign_to": {"type": "string", "description": "delete 时可选：将该节点下题目与记录转移到的目标 node_id"},
                },
                "required": ["action", "node_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_problems",
            "description": "修改题库题目信息、删除题目、或清除并刷新某题的板书/引导缓存。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["update", "delete", "refresh_board"]},
                    "problem_id": {"type": "string", "description": "题 ID；未填时默认使用当前板书题"},
                    "stem_md": {"type": "string"},
                    "official_solution_md": {"type": "string"},
                    "node_id": {"type": "string"},
                    "source": {"type": "string"},
                    "prereq_tags": {"type": "array", "items": {"type": "string"}},
                    "clear_cache": {"type": "boolean", "description": "update 时是否清空已缓存的板书骨架与引导"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_notes",
            "description": "新增、修改或删除 0-RAG 静态《课堂二级结论与独门方法》Markdown 笔记，立即热生效。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["upsert", "delete"]},
                    "note_id": {"type": "string", "description": "笔记 ID，如 note-taylor-order 或 note-my-rule"},
                    "title": {"type": "string", "description": "upsert 时必填：结论标题"},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "upsert 时的标签列表"},
                    "trigger": {"type": "string", "description": "触发特征 / 适用条件"},
                    "formula": {"type": "string", "description": "核心公式 / 口诀（行内公式用 $...$）"},
                    "counter": {"type": "string", "description": "典型反例或禁忌"},
                    "chapter": {"type": "string", "description": "所属章节名"},
                },
                "required": ["action", "note_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_app_settings",
            "description": "读取当前软件设置（外观主题、思考强度、当前模型、API Base URL、前置性格提示词）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_app_settings",
            "description": "直接修改软件设置并立即在前端与后端热生效（可切换深/浅色主题、调整思考强度、修改性格提示词、切换模型或修改 API 地址/Key）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "theme": {"type": "string", "enum": ["light", "dark"], "description": "外观主题：light 浅色 / dark 深色"},
                    "reasoning_effort": {
                        "type": "string",
                        "enum": list(VALID_REASONING_EFFORTS),
                        "description": "思考强度：off 关闭 / low 低 / medium 中 / high 高 / xhigh 极高",
                    },
                    "persona_prompt": {"type": "string", "description": "前置性格与表达风格提示词（传空字符串可清空）"},
                    "llm_model": {"type": "string", "description": "模型名称"},
                    "llm_base_url": {"type": "string", "description": "OpenAI 兼容 API Base URL"},
                    "llm_api_key": {"type": "string", "description": "API Key"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_app_ui",
            "description": "直接操控软件前端界面（切换视图、打开/关闭左侧板书、调节分栏宽度比例、打开设置或导入弹窗）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "switch_view", "open_board", "close_board", "set_board_ratio",
                            "open_settings", "open_import", "toggle_hint", "toggle_official",
                            "focus_step", "close_modals",
                        ],
                    },
                    "view": {"type": "string", "enum": ["chat", "map"], "description": "action=switch_view 时目标视图"},
                    "problem_id": {"type": "string", "description": "action=open_board 时的题 ID"},
                    "step_id": {"type": "string", "description": "action=focus_step 时目标步骤 ID（如 s1 / s2）"},
                    "ratio": {"type": "number", "description": "action=set_board_ratio 时左侧板书占比（0.28~0.68）"},
                    "import_kind": {"type": "string", "enum": ["textbook", "problemset"], "description": "action=open_import 时弹窗类型"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_problem_detail",
            "description": "读取题库中指定题目的完整详情；当需要核对解析册/原版答案讲解时传 include_official=true。",
            "parameters": {
                "type": "object",
                "properties": {
                    "problem_id": {"type": "string", "description": "题库题 ID；留空时默认当前板书题"},
                    "include_official": {"type": "boolean", "description": "是否同时读取 official_solution_md 真值解析（用户要求只给题目/不要答案时必须为 false）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_knowledge_nodes",
            "description": "按关键词检索全部知识点节点（题库动态生长后节点很多，用此工具精准定位任意章节或专题 node_id）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "章节名、题型名或 slug 关键词"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 25"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_system_overview",
            "description": "一键读取本软件实时数据总览（题库各来源数量、二级结论笔记文件统计、白名单、错点地图汇总、已导出 PDF 数与当前设置）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_exports",
            "description": "管理已导出的 A4 PDF 练习卷（查看列表、用系统默认阅读器打开、在文件夹中定位、删除单个或全部 PDF）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "open", "reveal", "delete", "clear_all"]},
                    "filename": {"type": "string", "description": "open / reveal / delete 时的 PDF 文件名"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_sessions",
            "description": "管理左侧历史对话（列出全部历史会话、重命名指定会话、删除指定会话、或清理除当前会话外的全部历史对话）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "rename", "delete", "clear_others"]},
                    "session_id": {"type": "string", "description": "rename / delete 时的会话 ID（rename 未传时默认当前会话）"},
                    "title": {"type": "string", "description": "rename 时的新标题"},
                },
                "required": ["action"],
            },
        },
    },
]

_TOOL_META_LABELS = {
    "record_attempt": "已同步错点",
    "delete_or_clear_attempts": "已清理错题",
    "draw_problems": "已抽题",
    "export_pdf_worksheet": "已生成 PDF",
    "generate_isomorphic_problem": "已生成同构题",
    "get_map_status": "已读取错点地图",
    "manage_knowledge_nodes": "已调整题型节点",
    "search_problems": "已检索题库",
    "manage_problems": "已管理题库",
    "lookup_notes": "已查课堂笔记",
    "manage_notes": "已更新笔记",
    "build_board_skeleton": "已生成板书",
    "update_whitelist": "已更新白名单",
    "add_custom_problem": "已录入新题",
    "backup_database": "已备份数据库",
    "get_app_settings": "已读取设置",
    "update_app_settings": "已修改软件设置",
    "control_app_ui": "已操控界面",
    "manage_exports": "已管理 PDF",
    "manage_sessions": "已管理历史对话",
    "get_problem_detail": "已读取题目详情",
    "list_knowledge_nodes": "已检索知识点节点",
    "get_system_overview": "已读取系统总览",
}


_PROBLEM_ONLY_RE = re.compile(
    r"(只给|只要|只出|仅给|仅出|单出).{0,6}(题|练习)|"
    r"(不|别|不要|不用|先不|先别|勿).{0,6}(给|开|出|生成|写|显示|剧透|看).{0,6}(板书|答案|解析|提示|思路|步骤)|"
    # P2：新增真实口语触发词
    r"别剧透|不要剧透|我自己做|自己先做|无答案|不要答案|不给答案|别给答案"
)

# 绝不触发“只给题目模式”的说法（“不要用提示里的结论”之类其实是在问思路）
_PROBLEM_ONLY_NEGATION_RE = re.compile(
    r"(不|别|勿|无需|不用).{0,4}(用|按|照|参考|依赖).{0,6}(提示|板书|解析|答案).{0,8}(里|中|的)"
)


def _wants_problem_only(text: str) -> bool:
    if not text:
        return False
    if _PROBLEM_ONLY_NEGATION_RE.search(text):
        return False
    return bool(_PROBLEM_ONLY_RE.search(text))


def _should_bypass_step_qa(text: str) -> bool:
    """
    在板书聚焦态下，纯数学单步追问继续直连 tool_step_qa（保住单步隔离与 2 轮逃生阀）；
    凡涉及明确的 Agent 操作指令（记/清错题、导出/删 PDF、查地图、出题、改设置/主题/思考强度、控界面、管会话/笔记/节点等），进入 ReAct Agent 循环真实执行。
    """
    if _wants_problem_only(text):
        return True
    patterns = (
        r"(出|来|给|生成|刷|整).{0,18}(道题|练习|小测|混编|同构|变式题|讲义|卷|pdf|PDF)",
        r"白名单|刚学完|学完了|移出白名单|移除.{0,8}白名单",
        r"(做|写|生成|重构|重写|重做|重新|重建|换一道|打开|关闭|收起|刷新|更新|展开|细化|详细|补全).{0,8}板书|帮我给这道题.{0,6}板书|板书.{0,8}(太简单|太简略|太粗|不够详细|详细|展开|多拆|重构|重写)",
        r"(加入|写进|写入|记入|清理|清空|清除|删除|删掉|删了|重置|撤销).{0,8}(错点|错题|记录|历史|对话|笔记|节点|题目|PDF|pdf)|(?:把|将).{0,10}(错点|错题|记录|历史|对话|笔记|节点|这道题|那个题|这题|题目|PDF|pdf).{0,4}(删除|删掉|删了|清理|清空|清除|移出)",
        r"记错|记为错|记一笔|打卡|标记为|独立做对|纯粗心|错题本",
        r"pdf|PDF|打印|导出|讲义|试卷|卷子|题单|练习册",
        r"错点地图|薄弱错点|健康度|红灯有哪些|查一下.{0,10}(错点|薄弱|笔记|二级结论|题库|设置)|搜一下|题库里有|备份数据库|录入题库|录入新题|再来一道|同构微调",
        r"(切换|改|换|调|设置|打开|开启|关闭).{0,8}(深色|浅色|暗黑|夜间|主题|深色模式|浅色模式|暗黑模式|夜间模式|思考强度|推理强度|模型|性格|提示词|设置|导入|分栏|宽度|比例)",
        r"思考强度|推理强度|重命名.{0,6}(对话|会话|节点)|新建.{0,6}(节点|笔记)|(?:帮我|请)?(?:修改|编辑|更新|改一下).{0,4}(笔记|题干|解析)",
        # P2：补全缺失的真实操作指令，并避免“把题目里的 sin x 改成 cos x / 求极限的模式”误命中
        r"把主题调(暗|亮)|调(暗|亮)主题|换成(深色|浅色|暗黑)|切(换)?成(深色|浅色|暗黑)",
        r"(展开|打开|显示).{0,6}(提示|原版解析|原题解析|标准答案)|(?:直接|给我|我要|我想)?(?:看看答案|看答案|对一下答案|核对答案)",
    )
    return any(re.search(p, text or "") for p in patterns)


async def _execute_tool_call(
    fn_name: str,
    args: dict[str, Any],
    *,
    session_id: str,
    active_problem: dict[str, Any] | None,
    recent_problem_ids: list[str],
    blind_mode_default: bool,
    side_effects: dict[str, Any],
) -> dict[str, Any]:
    """执行单个 Agent 工具并记录 UI 副作用。"""
    if fn_name == "record_attempt":
        pid = args.get("problem_id") or (active_problem["id"] if active_problem else None) or (recent_problem_ids[-1] if recent_problem_ids else None)
        if not pid:
            return {"ok": False, "error": "没有指定 problem_id，且当前未打开任何题目。请提示用户先发题/开板书或指定题目。"}
        rec = tool_record_attempt(
            node_id=args.get("node_id"),
            problem_id=pid,
            outcome=args.get("outcome", "bad"),
            stuck_stage=args.get("stuck_stage"),
            one_line_reason=args.get("one_line_reason"),
            is_overtime=bool(args.get("is_overtime")),
        )
        side_effects["recorded_attempts"].append(rec)
        return {"ok": True, **rec}

    if fn_name == "draw_problems":
        use_blind = bool(args.get("blind_mode") or blind_mode_default)
        res = await tool_draw_problems(
            topic=args.get("topic"),
            node_id=args.get("node_id"),
            count=args.get("count", 2),
            blind_mode=use_blind,
            weak_focus=bool(args.get("weak_focus")),
        )
        side_effects["problems"].extend(res["problems"])
        side_effects["blind_mode"] = side_effects["blind_mode"] or use_blind
        return {
            "ok": True,
            "count": len(res["problems"]),
            "problem_ids": [p["id"] for p in res["problems"]],
            "iso_generated_count": res["iso_generated_count"],
            "blocked_missing_tags": res["blocked_missing_tags"],
        }

    if fn_name == "export_pdf_worksheet":
        res = await tool_export_pdf_worksheet(
            title=args.get("title"),
            topic=args.get("topic"),
            node_ids=args.get("node_ids"),
            problem_ids=args.get("problem_ids"),
            count=args.get("count", 6),
            style=args.get("style", "worksheet"),
            blind_mode=bool(args.get("blind_mode") or blind_mode_default),
            weak_focus=bool(args.get("weak_focus")),
            include_notes=bool(args.get("include_notes", True)),
            include_answers=bool(args.get("include_answers", True)),
            workspace_mm=int(args.get("workspace_mm", 52)),
        )
        if res.get("ok") and res.get("pdf"):
            pdf_public = {k: v for k, v in res["pdf"].items() if k != "abs_path"}
            side_effects["pdf_exports"].append(pdf_public)
            return {
                "ok": True,
                "filename": pdf_public["filename"],
                "title": pdf_public["title"],
                "style_label": pdf_public["style_label"],
                "problem_count": pdf_public["problem_count"],
                "size_kb": pdf_public["size_kb"],
                "include_notes": pdf_public["include_notes"],
                "include_answers": pdf_public["include_answers"],
                "blind_mode": pdf_public["blind_mode"],
                "blocked_missing_tags": res.get("blocked_missing_tags", []),
            }
        return res

    if fn_name == "generate_isomorphic_problem":
        tpl_id = args.get("template_problem_id") or (active_problem["id"] if active_problem else None) or (recent_problem_ids[-1] if recent_problem_ids else None)
        if not tpl_id:
            return {"ok": False, "error": "缺少 template_problem_id 且当前无打开题目"}
        new_prob = await tool_generate_isomorphic_problem(tpl_id)
        sanitized = _sanitize_problem_for_client(new_prob, blind_mode=False)
        side_effects["problems"].append(sanitized)
        return {"ok": True, "problem_id": new_prob["id"], "source": new_prob["source"], "node_id": new_prob["node_id"]}

    if fn_name == "get_map_status":
        return {"ok": True, **tool_get_map_status(filter_bucket=args.get("filter_bucket"))}

    if fn_name == "search_problems":
        return {
            "ok": True,
            **tool_search_problems(
                keyword=args.get("keyword"),
                node_id=args.get("node_id"),
                only_unseen=bool(args.get("only_unseen")),
                limit=int(args.get("limit", 10)),
                ignore_whitelist=bool(args.get("ignore_whitelist")),
            ),
        }

    if fn_name == "lookup_notes":
        return {"ok": True, **tool_lookup_notes(query=args.get("query"), note_id=args.get("note_id"))}

    if fn_name == "build_board_skeleton":
        if side_effects.get("problem_only"):
            return {
                "ok": False,
                "blocked": True,
                "reason": "用户明确要求只给题目、不要板书或答案，禁止调用 build_board_skeleton，请直接输出题目即可。",
            }
        target_pid = args.get("problem_id")
        if not target_pid and not args.get("problem_text"):
            target_pid = (active_problem["id"] if active_problem else None) or (
                recent_problem_ids[-1] if recent_problem_ids else None
            )
        board_res = await tool_build_board_skeleton(
            problem_id=target_pid,
            problem_text=args.get("problem_text"),
            force_refresh=bool(args.get("force_refresh")),
            user_instruction=args.get("user_instruction"),
        )
        side_effects["board_problem"] = board_res["problem"]
        side_effects["board_skeleton"] = board_res["skeleton"]
        side_effects["matched_notes"] = board_res["matched_notes"]
        return {
            "ok": True,
            "problem_id": board_res["problem"]["id"],
            "source": board_res["problem"]["source"],
            "steps_count": len(board_res["skeleton"].get("steps", [])),
            "rebuilt": bool(args.get("force_refresh")) or not board_res.get("cached"),
        }

    if fn_name == "update_whitelist":
        wl_res = tool_update_whitelist(
            add_tags=args.get("add_tags"),
            remove_tags=args.get("remove_tags"),
        )
        side_effects["whitelist_tags"] = wl_res["whitelist"]
        return {"ok": True, **wl_res}

    if fn_name == "add_custom_problem":
        prob = await _ingest_custom_problem(args["stem_md"], source=args.get("source") or "你发送的题目")
        sanitized = _sanitize_problem_for_client(prob, blind_mode=False)
        side_effects["problems"].append(sanitized)
        return {"ok": True, "problem_id": prob["id"], "node_id": prob["node_id"], "source": prob["source"]}

    if fn_name == "backup_database":
        dest = backup_database(force=True)
        return {"ok": True, "backup_path": str(dest) if dest else None}

    if fn_name == "delete_or_clear_attempts":
        scope = str(args.get("scope") or "").strip().lower()
        # P0-2：⛔ 绝不默认 scope="all"！缺失或非法 scope 一律拒绝执行，避免误清空全部错题。
        if scope not in ("all", "node", "problem", "attempt", "last_n", "last"):
            return {
                "ok": False,
                "error": "缺少明确的 scope 参数（可选：all/node/problem/attempt/last_n）",
            }
        if scope == "last_n":
            scope = "last"
        pid = args.get("problem_id")
        if scope == "problem" and not pid:
            pid = (active_problem["id"] if active_problem else None) or (recent_problem_ids[-1] if recent_problem_ids else None)
        res = delete_attempts(
            scope=scope,
            node_id=args.get("node_id"),
            problem_id=pid,
            attempt_id=args.get("attempt_id"),
            outcome=args.get("outcome"),
            last_n=args.get("last_n"),
        )
        snap = get_map_snapshot()
        side_effects["map_changed"] = True
        side_effects["red_count"] = snap["red_count"]
        return {
            "ok": True,
            **res,
            "red_count": snap["red_count"],
            "counts": snap["counts"],
            "remaining_active_nodes": len(snap["nodes"]),
        }

    if fn_name == "manage_knowledge_nodes":
        action = str(args.get("action") or "").strip().lower()
        nid = str(args.get("node_id") or "").strip()
        if action == "create":
            created = ensure_knowledge_node(
                nid,
                str(args.get("name") or nid),
                chapter_id=str(args.get("chapter_id") or "ch-ext"),
                chapter_label=str(args.get("chapter_label") or "专题拓展"),
            )
            side_effects["map_changed"] = True
            return {"ok": True, "node": created}
        if action == "rename":
            updated = update_knowledge_node(
                nid,
                name=args.get("name"),
                chapter_id=args.get("chapter_id"),
                chapter_label=args.get("chapter_label"),
            )
            if not updated:
                return {"ok": False, "error": f"未找到节点: {nid}"}
            side_effects["map_changed"] = True
            return {"ok": True, "node": updated}
        if action == "delete":
            res = delete_knowledge_node(nid, reassign_to=args.get("reassign_to"))
            snap = get_map_snapshot()
            side_effects["map_changed"] = True
            side_effects["red_count"] = snap["red_count"]
            return {"ok": res["deleted"], **res, "red_count": snap["red_count"]}
        return {"ok": False, "error": f"不支持的节点操作: {action}"}

    if fn_name == "manage_problems":
        action = str(args.get("action") or "").strip().lower()
        pid = args.get("problem_id") or (active_problem["id"] if active_problem else None) or (recent_problem_ids[-1] if recent_problem_ids else None)
        if not pid:
            return {"ok": False, "error": "缺少 problem_id 且当前无打开题目"}
        if action == "update":
            updated = update_problem(
                pid,
                stem_md=args.get("stem_md"),
                official_solution_md=args.get("official_solution_md"),
                node_id=args.get("node_id"),
                source=args.get("source"),
                prereq_tags=args.get("prereq_tags"),
                clear_cache=bool(args.get("clear_cache")),
            )
            if not updated:
                return {"ok": False, "error": f"未找到题目: {pid}"}
            side_effects["map_changed"] = True
            return {"ok": True, "problem": updated}
        if action == "delete":
            res = delete_problem(pid)
            snap = get_map_snapshot()
            side_effects["map_changed"] = True
            side_effects["red_count"] = snap["red_count"]
            if active_problem and active_problem.get("id") == pid:
                side_effects["ui_actions"].append({"action": "close_board"})
            return {"ok": res["deleted"], **res, "red_count": snap["red_count"]}
        if action == "refresh_board":
            board_res = await tool_build_board_skeleton(problem_id=pid, force_refresh=True)
            side_effects["board_problem"] = board_res["problem"]
            side_effects["board_skeleton"] = board_res["skeleton"]
            side_effects["matched_notes"] = board_res["matched_notes"]
            return {"ok": True, "problem_id": pid, "steps_count": len(board_res["skeleton"].get("steps", []))}
        return {"ok": False, "error": f"不支持的题库操作: {action}"}

    if fn_name == "manage_notes":
        action = str(args.get("action") or "").strip().lower()
        nid = str(args.get("note_id") or "").strip()
        if action == "upsert":
            note = upsert_note(
                note_id=nid,
                title=str(args.get("title") or nid),
                tags=list(args.get("tags") or []),
                trigger=str(args.get("trigger") or ""),
                formula=str(args.get("formula") or ""),
                counter=str(args.get("counter") or ""),
                chapter=str(args.get("chapter") or "AI 定制二级结论"),
            )
            side_effects["map_changed"] = True
            return {"ok": True, "note": note, "total_notes_count": len(load_all_notes())}
        if action == "delete":
            deleted = delete_note(nid)
            side_effects["map_changed"] = True
            return {"ok": deleted, "note_id": nid, "total_notes_count": len(load_all_notes())}
        return {"ok": False, "error": f"不支持的笔记操作: {action}"}

    if fn_name == "get_app_settings":
        rt = get_runtime_settings()
        raw_key = str(rt.get("llm_api_key") or "")
        masked_key = (raw_key[:4] + "***" + raw_key[-2:]) if len(raw_key) > 6 else ("已配置" if raw_key else "未配置")
        return {
            "ok": True,
            "theme": rt["theme"],
            "reasoning_effort": rt["reasoning_effort"],
            "llm_model": rt["llm_model"],
            "llm_base_url": rt["llm_base_url"],
            "llm_api_key_masked": masked_key,
            "persona_prompt": rt["persona_prompt"],
        }

    if fn_name == "update_app_settings":
        patch: dict[str, Any] = {}
        for k in ("theme", "reasoning_effort", "persona_prompt", "llm_model", "llm_base_url", "llm_api_key"):
            if k in args and args[k] is not None:
                patch[k] = args[k]
        if not patch:
            return {"ok": False, "error": "未提供任何要修改的设置项"}
        updated = save_runtime_settings(patch)
        side_effects["settings_updated"] = updated
        return {
            "ok": True,
            "updated_fields": sorted(patch.keys()),
            "theme": updated["theme"],
            "reasoning_effort": updated["reasoning_effort"],
            "llm_model": updated["llm_model"],
            "llm_base_url": updated["llm_base_url"],
            "persona_prompt": updated["persona_prompt"],
        }

    if fn_name == "control_app_ui":
        action = str(args.get("action") or "").strip().lower()
        if action == "open_board":
            if side_effects.get("problem_only"):
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": "用户明确要求只给题目、不要板书或答案，已阻止打开板书。",
                }
            pid = args.get("problem_id") or (active_problem["id"] if active_problem else None) or (recent_problem_ids[-1] if recent_problem_ids else None)
            if not pid:
                return {"ok": False, "error": "未指定 problem_id 且当前无最近题目"}
            board_res = await tool_build_board_skeleton(problem_id=pid)
            side_effects["board_problem"] = board_res["problem"]
            side_effects["board_skeleton"] = board_res["skeleton"]
            side_effects["matched_notes"] = board_res["matched_notes"]
            side_effects["ui_actions"].append({"action": "switch_view", "view": "chat"})
            return {"ok": True, "action": "open_board", "problem_id": pid}
        if action == "toggle_hint":
            if side_effects.get("problem_only"):
                return {"ok": False, "blocked": True, "reason": "用户要求只给题目、不要提示。"}
            side_effects["ui_actions"].append({"action": "toggle_hint"})
            return {"ok": True, "action": "toggle_hint"}
        if action == "toggle_official":
            if side_effects.get("problem_only"):
                return {"ok": False, "blocked": True, "reason": "用户要求只给题目、不要答案或解析。"}
            side_effects["ui_actions"].append({"action": "toggle_official"})
            return {"ok": True, "action": "toggle_official"}
        if action == "focus_step":
            sid = str(args.get("step_id") or "").strip()
            if not sid:
                return {"ok": False, "error": "请提供 step_id（如 s1 / s2）"}
            side_effects["ui_actions"].append({"action": "focus_step", "step_id": sid})
            return {"ok": True, "action": "focus_step", "step_id": sid}
        if action == "close_modals":
            side_effects["ui_actions"].append({"action": "close_modals"})
            return {"ok": True, "action": "close_modals"}
        if action == "switch_view":
            view = str(args.get("view") or "chat").strip().lower()
            if view not in ("chat", "map"):
                return {"ok": False, "error": "view 仅支持 chat 或 map"}
            side_effects["ui_actions"].append({"action": "switch_view", "view": view})
            return {"ok": True, "action": "switch_view", "view": view}
        if action == "close_board":
            side_effects["ui_actions"].append({"action": "close_board"})
            return {"ok": True, "action": "close_board"}
        if action == "set_board_ratio":
            ratio = max(0.28, min(0.68, float(args.get("ratio", 0.48))))
            side_effects["ui_actions"].append({"action": "set_board_ratio", "ratio": ratio})
            return {"ok": True, "action": "set_board_ratio", "ratio": ratio}
        if action == "open_settings":
            side_effects["ui_actions"].append({"action": "open_settings"})
            return {"ok": True, "action": "open_settings"}
        if action == "open_import":
            kind = str(args.get("import_kind") or "textbook")
            if kind not in ("textbook", "problemset"):
                kind = "textbook"
            side_effects["ui_actions"].append({"action": "open_import", "import_kind": kind})
            return {"ok": True, "action": "open_import", "import_kind": kind}
        return {"ok": False, "error": f"不支持的界面动作: {action}"}

    if fn_name == "get_problem_detail":
        pid = args.get("problem_id") or (active_problem["id"] if active_problem else None) or (recent_problem_ids[-1] if recent_problem_ids else None)
        if not pid:
            return {"ok": False, "error": "未指定 problem_id 且当前无最近题目"}
        include_off = bool(args.get("include_official"))
        if include_off and side_effects.get("problem_only"):
            include_off = False
        prob = get_problem(pid, include_official=include_off)
        if not prob:
            return {"ok": False, "error": f"未找到题目: {pid}"}
        out = {
            "ok": True,
            "id": prob["id"],
            "source": prob["source"],
            "node_id": prob["node_id"],
            "prereq_tags": prob["prereq_tags"],
            "note_ids": prob["note_ids"],
            "stem_md": prob["stem_md"],
            "has_cached_hint": bool(prob.get("hint_json")),
            "has_cached_skeleton": bool(prob.get("skeleton_json")),
        }
        if include_off:
            out["official_solution_md"] = prob.get("official_solution_md", "")
        return out

    if fn_name == "list_knowledge_nodes":
        kw = str(args.get("keyword") or "").strip().lower()
        limit = max(1, min(60, int(args.get("limit") or 25)))
        all_nodes = list_nodes()
        if kw:
            matched = [
                n for n in all_nodes
                if kw in n["id"].lower()
                or kw in n["name"].lower()
                or kw in (n.get("chapter_label") or "").lower()
            ]
        else:
            matched = all_nodes
        return {
            "ok": True,
            "total_nodes": len(all_nodes),
            "matched_count": len(matched),
            "nodes": [
                {"id": n["id"], "name": n["name"], "chapter_label": n.get("chapter_label", "")}
                for n in matched[:limit]
            ],
        }

    if fn_name == "get_system_overview":
        snap = get_map_snapshot(include_empty=False)
        all_nodes = list_nodes()
        idx = get_notes_index()
        with get_conn() as conn:
            total_probs = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
            with_sol = conn.execute(
                "SELECT COUNT(*) FROM problems WHERE official_solution_md NOT LIKE '%待补全%'"
            ).fetchone()[0]
        wl = get_whitelist()
        rt = get_runtime_settings()
        return {
            "ok": True,
            "problems_total": total_probs,
            "problems_with_solution": with_sol,
            "nodes_total": len(all_nodes),
            "notes_total": len(idx.notes_by_id),
            "notes_by_file": {k: len(v) for k, v in idx.by_chapter.items()},
            "whitelist_count": len(wl),
            "whitelist": wl,
            "active_map_nodes": len(snap["nodes"]),
            "map_counts": snap["counts"],
            "exports_count": len(list_exported_pdfs()),
            "settings": {
                "theme": rt["theme"],
                "reasoning_effort": rt["reasoning_effort"],
                "llm_model": rt["llm_model"],
                "persona_prompt": rt["persona_prompt"],
            },
        }

    if fn_name == "manage_exports":
        action = str(args.get("action") or "list").strip().lower()
        root = SETTINGS.exports_dir.resolve()
        if action == "list":
            return {"ok": True, "exports": list_exported_pdfs()}
        if action == "clear_all":
            removed = 0
            for fp in root.glob("*.pdf"):
                fp.unlink(missing_ok=True)
                removed += 1
            html_dir = root / "_html"
            if html_dir.exists():
                for fp in html_dir.glob("*.html"):
                    fp.unlink(missing_ok=True)
            mf = root / "exports_meta.json"
            if mf.exists():
                mf.write_text("[]", encoding="utf-8")
            return {"ok": True, "deleted_count": removed}
        fname = str(args.get("filename") or "").strip()
        if not fname or not fname.endswith(".pdf") or "/" in fname or "\\" in fname or ".." in fname:
            return {"ok": False, "error": "请提供合法的 PDF 文件名"}
        target = (root / fname).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return {"ok": False, "error": f"未找到 PDF 文件: {fname}"}
        if action == "delete":
            target.unlink(missing_ok=True)
            html_pair = root / "_html" / (target.stem + ".html")
            html_pair.unlink(missing_ok=True)
            return {"ok": True, "deleted": fname}
        if action == "open":
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return {"ok": True, "opened": fname}
        if action == "reveal":
            if os.name == "nt":
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target.parent)])
            return {"ok": True, "revealed": fname}
        return {"ok": False, "error": f"不支持的导出管理动作: {action}"}

    if fn_name == "manage_sessions":
        action = str(args.get("action") or "list").strip().lower()
        if action == "list":
            return {"ok": True, "current_session_id": session_id, "sessions": list_chat_sessions(limit=50)}
        if action == "rename":
            target_sid = str(args.get("session_id") or session_id).strip()
            new_title = str(args.get("title") or "").strip()
            if not new_title:
                return {"ok": False, "error": "请提供新标题"}
            ok = rename_chat_session(target_sid, new_title)
            side_effects["sessions_changed"] = True
            return {"ok": ok, "session_id": target_sid, "title": new_title}
        if action == "delete":
            target_sid = str(args.get("session_id") or "").strip()
            if not target_sid:
                return {"ok": False, "error": "请指定要删除的 session_id"}
            ok = delete_chat_session(target_sid)
            side_effects["sessions_changed"] = True
            return {"ok": ok, "deleted_session_id": target_sid}
        if action == "clear_others":
            cnt = delete_other_chat_sessions(session_id)
            side_effects["sessions_changed"] = True
            return {"ok": True, "deleted_count": cnt, "kept_session_id": session_id}
        return {"ok": False, "error": f"不支持的会话管理动作: {action}"}

    return {"ok": False, "error": f"未知工具: {fn_name}"}


async def handle_chat(
    *,
    session_id: str,
    message: str,
    image_path: str | None = None,
    image_intent: str = "auto",
    active_problem_id: str | None = None,
    active_step_id: str | None = None,
    recent_problem_ids: list[str] | None = None,
    blind_mode: bool = False,
) -> dict[str, Any]:
    """唯一讲述 AI 统一编排入口（图片快速路 + 单步隔离直连路 + 多步 ReAct Agent 循环）。"""
    text = (message or "").strip()
    recent_ids = list(recent_problem_ids or [])

    # 1. 图片快速路径：区分“原题制板书”与“手写草稿纠错”
    if image_path:
        looks_like_sketch_query = bool(re.search(r"草稿|哪里.*错|错在哪|算错|步骤.*对|纠错|批改|看.*对不对", text))
        wants_board = image_intent == "problem" or (
            image_intent == "auto"
            and (not active_problem_id)
            and (not looks_like_sketch_query)
            and bool(re.search(r"板书|讲这|这道题|怎么做|求解|帮我解", text))
        )
        if wants_board:
            board_res = await tool_build_board_skeleton(problem_text=text, image_path=image_path)
            reply = "已在左侧为你识别并展开这道题的交互式板书（默认聚焦 **Step 1**）。先推一遍，卡在哪步就点对应步骤卡问我。"
            add_chat_turn(session_id, "user", text or "上传题图请求生成板书", problem_id=board_res["problem"]["id"], image_path=image_path)
            add_chat_turn(session_id, "assistant", reply, problem_id=board_res["problem"]["id"])
            return {
                "reply": reply,
                "meta_tag": "已生成交互式板书",
                "is_escape": False,
                "stuck_round": 0,
                "problems": [],
                "board_problem": board_res["problem"],
                "board_skeleton": board_res["skeleton"],
                "matched_notes": board_res["matched_notes"],
                "pdf_exports": [],
                "recorded_attempts": [],
                "executed_tools": ["build_board_skeleton"],
                "suggested_review": None,
                "whitelist_tags": None,
            }

        sketch_res = await tool_analyze_sketch(
            session_id=session_id,
            problem_id=active_problem_id,
            step_id=active_step_id,
            image_path=image_path,
            note=text,
        )
        return {
            "reply": sketch_res["reply"],
            "meta_tag": sketch_res["meta_tag"],
            "is_escape": False,
            "stuck_round": 0,
            "problems": [],
            "board_problem": None,
            "board_skeleton": None,
            "matched_notes": [],
            "pdf_exports": [],
            "recorded_attempts": [],
            "executed_tools": ["analyze_sketch"],
            "suggested_review": None,
            "whitelist_tags": None,
        }

    # 2. 单步锚定直连路径：纯数学追问严格隔离单题单步 + 2 轮逃生阀
    if active_problem_id and active_step_id and not _should_bypass_step_qa(text):
        qa_res = await tool_step_qa(
            session_id=session_id,
            problem_id=active_problem_id,
            step_id=active_step_id,
            user_message=text,
        )
        return {
            "reply": qa_res["reply"],
            "meta_tag": qa_res["meta_tag"],
            "is_escape": qa_res["is_escape"],
            "stuck_round": qa_res["stuck_round"],
            "problems": [],
            "board_problem": None,
            "board_skeleton": None,
            "matched_notes": [],
            "pdf_exports": [],
            "recorded_attempts": [],
            "executed_tools": [],
            "suggested_review": None,
            "whitelist_tags": None,
        }

    # 3. 真正的 ReAct 多步 Tool-Calling Agent 循环（最多 MAX_REACT_STEPS 轮）
    fixed_nodes = list_nodes()
    whitelist = get_whitelist()
    active_prob = get_problem(active_problem_id, include_official=False) if active_problem_id else None
    persona = get_runtime_settings().get("persona_prompt", "")
    sys_prompt = prepend_persona(
        build_agent_system_prompt(
            fixed_nodes,
            whitelist,
            active_problem=active_prob,
            active_step_id=active_step_id,
            recent_problem_ids=recent_ids,
        ),
        persona,
    )

    problem_only = _wants_problem_only(text)
    if problem_only:
        sys_prompt += (
            "\n\n【本轮硬性最高禁令：只给题目模式】\n"
            "用户本轮明确要求「只给题目 / 不要板书 / 不要答案 / 不要解析 / 不要提示」。\n"
            "- 只调用 draw_problems 或 search_problems 获取题目，严禁调用 build_board_skeleton 或打开板书/解析。\n"
            "- 最终回复只输出题目本身与来源，严禁包含任何提示、思路、步骤、公式推导或答案！"
        )

    recent_turns = get_recent_session_turns(session_id, limit=8)
    messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
    for t in recent_turns:
        messages.append({"role": t["role"], "content": t["content"]})
    messages.append({"role": "user", "content": text})

    side_effects: dict[str, Any] = {
        "problems": [],
        "problem_only": problem_only,
        "blind_mode": False,
        "board_problem": None,
        "board_skeleton": None,
        "matched_notes": [],
        "pdf_exports": [],
        "recorded_attempts": [],
        "whitelist_tags": None,
        "executed_tools": [],
        "map_changed": False,
        "red_count": None,
        "settings_updated": None,
        "ui_actions": [],
        "sessions_changed": False,
    }

    # P0-3：检测并清理 DeepSeek/模型偶发泄漏到正文的原始 DSML/XML 工具调用标签
    _dsml_leak_re = re.compile(
        r"<\s*[｜|]{1,2}\s*DSML\s*[｜|]{1,2}[\s\S]*?(?:</\s*[｜|]{1,2}\s*DSML\s*[｜|]{1,2}[^>]*>|$)|"
        r"<\s*(?:function_calls|invoke\s+name=)[\s\S]*?(?:</\s*(?:function_calls|invoke)\s*>|$)",
        re.IGNORECASE,
    )

    def _has_tool_markup_leak(content_text: str) -> bool:
        return bool(_dsml_leak_re.search(content_text or ""))

    def _strip_tool_markup_leak(content_text: str) -> str:
        cleaned = _dsml_leak_re.sub("", content_text or "")
        cleaned = re.sub(r"</?\s*[｜|]{1,2}\s*DSML\s*[｜|]{1,2}[^>]*>", "", cleaned, flags=re.IGNORECASE)
        return cleaned.strip()

    final_reply = ""
    dsml_retried = False
    for _step in range(MAX_REACT_STEPS):
        ai_msg = await llm_client.chat_with_tools(messages, AGENT_TOOLS, tool_choice="auto", max_tokens=2048)
        tool_calls = ai_msg.get("tool_calls") or []
        raw_content = (ai_msg.get("content") or "").strip()

        if not tool_calls:
            if _has_tool_markup_leak(raw_content):
                if not dsml_retried and _step < MAX_REACT_STEPS - 1:
                    dsml_retried = True
                    messages.append(
                        {
                            "role": "user",
                            "content": "系统提示：你刚才在正文中输出了原始 XML/DSML 工具标签。请改为使用标准结构化 tool_calls 调用工具，或直接用清晰中文给出最终答复，严禁输出任何 DSML/XML 标签。",
                        }
                    )
                    continue
                final_reply = _strip_tool_markup_leak(raw_content)
                break
            final_reply = raw_content
            break

        # 将模型的 tool_calls 消息原样追加进上下文（清理可能混入 content 的 DSML 碎片）
        messages.append(
            {
                "role": "assistant",
                "content": _strip_tool_markup_leak(raw_content) if _has_tool_markup_leak(raw_content) else raw_content,
                "tool_calls": tool_calls,
            }
        )

        for call in tool_calls:
            call_id = call.get("id") or f"call_{uuid.uuid4().hex[:8]}"
            fn_info = call.get("function") or {}
            fn_name = fn_info.get("name") or ""
            raw_args = fn_info.get("arguments")
            if raw_args is None or raw_args == "":
                args: Any = {}
                parse_err: str | None = None
            elif isinstance(raw_args, dict):
                args = dict(raw_args)
                parse_err = None
            else:
                try:
                    args = json.loads(str(raw_args))
                    parse_err = None if isinstance(args, dict) else "工具参数必须是 JSON 对象"
                except json.JSONDecodeError as je:
                    args = None
                    parse_err = f"工具参数 JSON 解析失败（{je.msg}），请重新生成完整合法的 JSON 对象参数"

            # P0-2：参数 JSON 截断或非法时，绝不静默以 {} 执行破坏性工具！
            if parse_err is not None:
                result: dict[str, Any] = {"ok": False, "error": parse_err}
            else:
                try:
                    result = await _execute_tool_call(
                        fn_name,
                        args,
                        session_id=session_id,
                        active_problem=active_prob,
                        recent_problem_ids=recent_ids,
                        blind_mode_default=blind_mode,
                        side_effects=side_effects,
                    )
                except Exception as err:
                    result = {"ok": False, "error": str(err)}

            if parse_err is None and fn_name not in side_effects["executed_tools"]:
                side_effects["executed_tools"].append(fn_name)
            # 更新本轮上下文里的 recent_ids 与 active_prob，便于后续步骤引用
            if side_effects["board_problem"]:
                bp = side_effects["board_problem"]
                active_prob = bp
                if bp["id"] not in recent_ids:
                    recent_ids.append(bp["id"])
            for p in side_effects["problems"]:
                if p["id"] not in recent_ids:
                    recent_ids.append(p["id"])

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )

    if _has_tool_markup_leak(final_reply):
        final_reply = _strip_tool_markup_leak(final_reply)

    if not final_reply and side_effects["executed_tools"]:
        try:
            final_reply = _strip_tool_markup_leak(await llm_client.chat(messages, temperature=0.2, max_tokens=800))
        except Exception:
            final_reply = ""

    if not final_reply:
        if side_effects["pdf_exports"]:
            latest_pdf = side_effects["pdf_exports"][-1]
            final_reply = f"已为你生成可打印 A4 PDF：**{latest_pdf['title']}**（共 {latest_pdf['problem_count']} 题，{latest_pdf['size_kb']} KB），点击下方卡片即可预览打印或下载。"
        elif side_effects["recorded_attempts"]:
            rec = side_effects["recorded_attempts"][-1]
            final_reply = (
                "已拦截纯粗心/笔误，不扣健康分。"
                if rec["intercepted_careless"]
                else f"已真实写入错点地图：当前健康度 **{rec['health']['display_pct']}**（{rec['health']['status_text']}）。"
            )
        elif side_effects["problems"]:
            final_reply = f"已严格按已学白名单为你挑出 **{len(side_effects['problems'])}** 道练习题，卡壳直接点题卡右下角生成板书："
        elif dsml_retried and not side_effects["executed_tools"]:
            final_reply = "抱歉，刚才模型输出格式异常，已自动拦截未执行误操作，请重试或换一种表述。"
        else:
            final_reply = "已完成操作，还有其他需要随时告诉我。"

    # 紧凑中文 meta_tag
    labels = [_TOOL_META_LABELS[t] for t in side_effects["executed_tools"] if t in _TOOL_META_LABELS]
    meta_tag = " · ".join(dict.fromkeys(labels[:3]))
    if side_effects["blind_mode"] and "draw_problems" in side_effects["executed_tools"]:
        meta_tag = "对话出题 · 无标签混编"

    add_chat_turn(session_id, "user", text)
    add_chat_turn(session_id, "assistant", final_reply)

    return {
        "reply": final_reply,
        "meta_tag": meta_tag,
        "is_escape": False,
        "stuck_round": 0,
        "problems": side_effects["problems"],
        "board_problem": side_effects["board_problem"],
        "board_skeleton": side_effects["board_skeleton"],
        "matched_notes": side_effects["matched_notes"],
        "pdf_exports": side_effects["pdf_exports"],
        "recorded_attempts": side_effects["recorded_attempts"],
        "executed_tools": side_effects["executed_tools"],
        "suggested_review": side_effects["recorded_attempts"][-1] if side_effects["recorded_attempts"] else None,
        "whitelist_tags": side_effects["whitelist_tags"],
        "map_changed": side_effects["map_changed"],
        "red_count": side_effects["red_count"],
        "settings_updated": side_effects["settings_updated"],
        "ui_actions": side_effects["ui_actions"],
        "sessions_changed": side_effects["sessions_changed"],
    }
