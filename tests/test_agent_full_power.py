from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from backend.agent import AGENT_TOOLS, _execute_tool_call, _should_bypass_step_qa
from backend.db import (
    delete_attempts,
    delete_knowledge_node,
    delete_other_chat_sessions,
    delete_problem,
    ensure_knowledge_node,
    get_map_snapshot,
    get_problem,
    list_chat_sessions,
    list_nodes,
    record_attempt_log,
    rename_chat_session,
    update_knowledge_node,
    update_problem,
    upsert_chat_session,
)
from backend.importer import init_database
from backend.notes_loader import delete_note, get_note_by_id, upsert_note
from backend.user_settings import get_runtime_settings, save_runtime_settings


def test_reasoning_effort_settings_persistence(tmp_path: Path):
    default_cfg = get_runtime_settings(data_dir=tmp_path)
    assert default_cfg["reasoning_effort"] == "medium"

    for level in ("off", "low", "medium", "high", "xhigh"):
        saved = save_runtime_settings({"reasoning_effort": level}, data_dir=tmp_path)
        assert saved["reasoning_effort"] == level
        assert get_runtime_settings(data_dir=tmp_path)["reasoning_effort"] == level

    # Invalid value should be ignored without breaking current setting
    saved_bad = save_runtime_settings({"reasoning_effort": "invalid"}, data_dir=tmp_path)
    assert saved_bad["reasoning_effort"] == "xhigh"


def test_delete_attempts_all_scopes(tmp_path: Path):
    db_file = tmp_path / "att.db"
    init_database(db_path=db_file, seed_demo_attempts=False)

    r1 = record_attempt_log("wzx-ch01-01", "limit-taylor", "bad", "思路转化卡壳", "错1", db_path=db_file)
    record_attempt_log("wzx-ch01-02", "limit-taylor", "warn", "审题/边界陷阱", "错2", db_path=db_file)
    record_attempt_log("wzx-ch01-07", "equiv-trap", "bad", "知识/结论盲区", "错3", db_path=db_file)
    assert len(get_map_snapshot(db_path=db_file)["nodes"]) == 2

    # 1. Delete single attempt by ID
    d1 = delete_attempts(scope="attempt", attempt_id=r1["attempt_id"], db_path=db_file)
    assert d1["deleted_count"] == 1

    # 2. Delete by node
    d2 = delete_attempts(scope="node", node_id="limit-taylor", db_path=db_file)
    assert d2["deleted_count"] == 1
    assert len(get_map_snapshot(db_path=db_file)["nodes"]) == 1

    # 3. Delete all (with automatic backup)
    d3 = delete_attempts(scope="all", db_path=db_file)
    assert d3["deleted_count"] == 1
    assert d3["backup_path"] is not None
    assert get_map_snapshot(db_path=db_file)["nodes"] == []


def test_node_problem_note_and_session_management(tmp_path: Path):
    db_file = tmp_path / "crud.db"
    init_database(db_path=db_file, seed_demo_attempts=False)

    # Node create / rename / delete
    n = ensure_knowledge_node("test-node", "测试节点", chapter_id="ch09", chapter_label="第 9 章", db_path=db_file)
    renamed = update_knowledge_node(n["id"], name="测试节点-改名", db_path=db_file)
    assert renamed is not None and renamed["name"] == "测试节点-改名"
    del_n = delete_knowledge_node(n["id"], db_path=db_file)
    assert del_n["deleted"] is True
    assert all(x["id"] != n["id"] for x in list_nodes(db_path=db_file))

    # Problem update / delete
    upd_p = update_problem("wzx-ch01-01", source="更新来源", clear_cache=True, db_path=db_file)
    assert upd_p is not None and upd_p["source"] == "更新来源"
    del_p = delete_problem("wzx-ch01-01", db_path=db_file)
    assert del_p["deleted"] is True
    assert get_problem("wzx-ch01-01", db_path=db_file) is None

    # Notes upsert / update / delete
    notes_dir = tmp_path / "notes"
    created_note = upsert_note(
        "note-test-01",
        "测试二级结论",
        ["0/0型极限", "测试"],
        "看到测试特征",
        "$a+b=c$",
        "注意符号",
        notes_dir=notes_dir,
    )
    assert created_note["id"] == "note-test-01"
    updated_note = upsert_note(
        "note-test-01",
        "测试二级结论-更新",
        ["0/0型极限"],
        "看到更新特征",
        "$a^2+b^2=c^2$",
        "注意范围",
        notes_dir=notes_dir,
    )
    assert updated_note["title"] == "测试二级结论-更新"
    assert delete_note("note-test-01", notes_dir=notes_dir) is True
    assert get_note_by_id("note-test-01", notes_dir=notes_dir) is None

    # Session rename / clear others
    upsert_chat_session("s1", title_hint="第一会话", db_path=db_file)
    upsert_chat_session("s2", title_hint="第二会话", db_path=db_file)
    assert rename_chat_session("s1", "改名会话", db_path=db_file) is True
    assert delete_other_chat_sessions("s1", db_path=db_file) == 1
    sessions = list_chat_sessions(db_path=db_file)
    assert len(sessions) == 1 and sessions[0]["title"] == "改名会话"


def test_agent_full_tools_registered_and_ui_control_executes():
    tool_names = {t["function"]["name"] for t in AGENT_TOOLS}
    expected = {
        "delete_or_clear_attempts",
        "manage_knowledge_nodes",
        "manage_problems",
        "manage_notes",
        "get_app_settings",
        "update_app_settings",
        "control_app_ui",
        "manage_exports",
        "manage_sessions",
    }
    assert expected.issubset(tool_names)

    # Bypass regex triggers on software control & cleanup commands
    assert _should_bypass_step_qa("帮我清空错题") is True
    assert _should_bypass_step_qa("把软件切换成深色模式") is True
    assert _should_bypass_step_qa("把思考强度调到极高") is True
    assert _should_bypass_step_qa("帮我打开错点地图") is True
    assert _should_bypass_step_qa("清空其他历史对话") is True

    # Execute control_app_ui & get_app_settings directly
    side_effects = {
        "problems": [],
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
    ui_res = asyncio.run(
        _execute_tool_call(
            "control_app_ui",
            {"action": "switch_view", "view": "map"},
            session_id="test-s",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=side_effects,
        )
    )
    assert ui_res["ok"] is True
    assert side_effects["ui_actions"] == [{"action": "switch_view", "view": "map"}]

    cfg_res = asyncio.run(
        _execute_tool_call(
            "get_app_settings",
            {},
            session_id="test-s",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=side_effects,
        )
    )
    assert cfg_res["ok"] is True
    assert "reasoning_effort" in cfg_res


def test_problem_only_hard_block_and_expanded_agent_tools():
    from backend.agent import _execute_tool_call, _wants_problem_only, AGENT_TOOLS

    init_database(seed_demo_attempts=False)
    tool_names = {t["function"]["name"] for t in AGENT_TOOLS}
    for required in ("get_problem_detail", "list_knowledge_nodes", "get_system_overview", "control_app_ui"):
        assert required in tool_names

    assert _wants_problem_only("给我出 1 道极限题，只给题目不要板书不要答案") is True
    assert _wants_problem_only("先别剧透解析和提示") is True
    assert _wants_problem_only("帮我生成这道题的板书") is False

    se = {
        "problems": [],
        "problem_only": True,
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
    blk_board = asyncio.run(
        _execute_tool_call(
            "build_board_skeleton",
            {"problem_id": "wzx-ch01-01"},
            session_id="test-po",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=se,
        )
    )
    assert blk_board["ok"] is False and blk_board.get("blocked") is True
    assert se["board_skeleton"] is None

    blk_open = asyncio.run(
        _execute_tool_call(
            "control_app_ui",
            {"action": "open_board", "problem_id": "wzx-ch01-01"},
            session_id="test-po",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=se,
        )
    )
    assert blk_open["ok"] is False and blk_open.get("blocked") is True

    nodes_res = asyncio.run(
        _execute_tool_call(
            "list_knowledge_nodes",
            {"keyword": "泰勒", "limit": 5},
            session_id="test-po",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=se,
        )
    )
    assert nodes_res["ok"] is True and len(nodes_res["nodes"]) >= 1

    ov_res = asyncio.run(
        _execute_tool_call(
            "get_system_overview",
            {},
            session_id="test-po",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=se,
        )
    )
    assert ov_res["ok"] is True and "problems_total" in ov_res and "notes_total" in ov_res

    det_res = asyncio.run(
        _execute_tool_call(
            "get_problem_detail",
            {"problem_id": "wzx-ch01-01", "include_official": True},
            session_id="test-po",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=se,
        )
    )
    assert det_res["ok"] is True
    assert "official_solution_md" not in det_res  # blocked under problem_only!
