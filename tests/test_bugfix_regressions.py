from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.agent import _resolve_problem_image_abs, _should_bypass_step_qa
from backend.config import SETTINGS
from backend.db import (
    append_chat_message,
    ensure_knowledge_node,
    get_chat_session_messages,
    get_problem,
    insert_problem,
    list_nodes,
    upsert_chat_session,
)
from backend.importer import import_jsonl, init_database
from backend.main import app
from backend.tiku_bridge import convert_bundle_to_jsonl_async


def test_import_jsonl_supports_dynamic_nodes_on_restart(tmp_path: Path):
    """P0 regression: importing dynamic nodes to JSONL must not crash startup init_database()."""
    db_file = tmp_path / "restart.db"
    imports_dir = tmp_path / "imports"
    imports_dir.mkdir()
    init_database(db_path=db_file, imports_dir=imports_dir, seed_demo_attempts=False)

    dyn_jsonl = imports_dir / "user_dynamic.jsonl"
    rec = {
        "id": "dyn-prob-01",
        "source": "自定义模拟卷 · #01",
        "node_id": "double-integral-polar",
        "node_name": "二重积分 · 极坐标换元",
        "chapter_id": "ch05",
        "chapter_label": "第 5 章",
        "prereq_tags": ["二重积分"],
        "note_ids": [],
        "stem_md": r"计算 $\iint_D (x^2+y^2)\,dx\,dy$",
        "stem_image": None,
        "official_solution_md": "利用极坐标计算即可",
    }
    dyn_jsonl.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")

    # Simulate cold restart / init_database re-importing all JSONLs
    res = init_database(db_path=db_file, imports_dir=imports_dir, seed_demo_attempts=False)
    assert res["problems_imported"] == 1
    nodes = {n["id"]: n for n in list_nodes(db_path=db_file)}
    assert "double-integral-polar" in nodes
    assert nodes["double-integral-polar"]["name"] == "二重积分 · 极坐标换元"
    assert get_problem("dyn-prob-01", db_path=db_file) is not None


def test_convert_bundle_async_inside_running_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0 regression: .zip import with auto_tag=True must not raise asyncio.run() error in async loop."""
    import asyncio
    from backend import tiku_bridge

    async def _fake_auto_tag(record, image_abs):
        record["official_solution_md"] = "mocked solution"
        return record

    monkeypatch.setattr(tiku_bridge, "_auto_tag_record", _fake_auto_tag)

    bundle_zip = tmp_path / "bundle_async.zip"
    with zipfile.ZipFile(bundle_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"protocol": "scan_bundle_v1"}))
        zf.writestr(
            "questions.jsonl",
            json.dumps({"id": "q1", "stem": r"求 $\lim_{x\to 0}\frac{\sin x}{x}$"}, ensure_ascii=False) + "\n",
        )

    db_file = tmp_path / "async_bundle.db"
    init_database(db_path=db_file, imports_dir=tmp_path / "empty", seed_demo_attempts=False)

    async def _run():
        return await convert_bundle_to_jsonl_async(
            bundle_zip,
            prefix="async_test",
            auto_tag=True,
            import_to_db=True,
            out_jsonl=tmp_path / "async_test.jsonl",
            problems_img_dir=tmp_path / "imgs",
            db_path=db_file,
        )

    res = asyncio.run(_run())
    assert res["imported_count"] == 1
    p = get_problem("async_test-q1", include_official=True, db_path=db_file)
    assert p is not None and p["official_solution_md"] == "mocked solution"


def test_session_persists_board_problem_and_active_problem(tmp_path: Path):
    """Bug #1 regression: session messages preserve board_problem and active_problem summary."""
    db_file = tmp_path / "board_persist.db"
    init_database(db_path=db_file, seed_demo_attempts=False)

    sid = "sess-board-reopen"
    upsert_chat_session(sid, title_hint="测试板书持久化", active_problem_id="wzx-ch01-01", db_path=db_file)
    append_chat_message(
        sid,
        "assistant",
        "已为你生成交互式板书",
        meta_tag="已生成板书",
        payload={
            "problems": [],
            "pdf_exports": [],
            "board_problem": {
                "id": "wzx-ch01-01",
                "source": "武忠祥严选题 · 第1章 #01",
                "node_id": "limit-taylor",
                "stem_md": r"$\lim_{x\to 0}\frac{\tan x - \sin x}{x^3}$",
            },
        },
        db_path=db_file,
    )

    detail = get_chat_session_messages(sid, db_path=db_file)
    assert detail is not None
    assert detail["session"]["active_problem"]["id"] == "wzx-ch01-01"
    assert detail["messages"][0]["board_problem"]["id"] == "wzx-ch01-01"


def test_image_path_traversal_blocked():
    """Security regression: arbitrary absolute or parent-traversal paths are rejected."""
    assert _resolve_problem_image_abs(r"C:\Windows\System32\drivers\etc\hosts") is None
    assert _resolve_problem_image_abs("../../backend/config.py") is None
    with TestClient(app) as client:
        r = client.post(
            "/api/chat",
            json={
                "session_id": "sec-test",
                "message": "看图",
                "image_path": "../../backend/config.py",
            },
        )
        assert r.status_code == 400


def test_step_qa_bypass_does_not_misfire_on_math_questions():
    """Normal step questions mentioning notes/variants stay in single-step QA; real Agent commands bypass."""
    assert _should_bypass_step_qa("这一步为什么不能用笔记里的等价无穷小？") is False
    assert _should_bypass_step_qa("这个变形怎么来的，我有点懵") is False
    assert _should_bypass_step_qa("帮我把这道题加入错点地图") is True
    assert _should_bypass_step_qa("给我出 2 道泰勒展开的练习题") is True
    assert _should_bypass_step_qa("导出可打印 PDF 练习卷") is True
    assert _should_bypass_step_qa("我刚学完定积分区间再现，加入白名单") is True
    assert _should_bypass_step_qa("你的板书写的太简单了，可以详细一点吗，重构板书") is True


def test_nodes_api_returns_registered_nodes():
    with TestClient(app) as client:
        r = client.get("/api/nodes")
        assert r.status_code == 200
        nodes = r.json()["nodes"]
        assert len(nodes) >= 10
        assert any(n["id"] == "limit-taylor" for n in nodes)


def test_notes_loader_preserves_zero_over_zero_tag():
    from backend.notes_loader import load_all_notes

    note = load_all_notes()["note-taylor-order"]
    assert "0/0型极限" in note["tags"]
    assert "0" not in note["tags"]


def test_import_large_file_over_40mb_and_limit_check(monkeypatch):
    import io
    from dataclasses import replace

    import backend.main as main_mod
    from backend.config import SETTINGS

    header = (
        "# 大文件流式导入测试\n\n"
        "## note-large-stream | 大文件流式导入结论\n"
        "- **标签**: 测试, 大文件\n"
        "- **触发特征 / 适用条件**: 文件超过40MB\n"
        "- **核心公式 / 口诀**: $x \\to 0$\n"
        "- **典型反例**: 无\n\n"
    ).encode("utf-8")
    pad_size = 42 * 1024 * 1024
    big_bytes = header + (b" " * (pad_size - len(header)))
    created: list[Path] = []
    try:
        with TestClient(main_mod.app) as client:
            r = client.post(
                "/api/import/textbook",
                files={"file": ("pytest_big_42mb.md", io.BytesIO(big_bytes), "text/markdown")},
                data={"auto_extract": "false"},
            )
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["notes_added"] == 1
            created.append(SETTINGS.notes_dir / Path(data["saved_file"]).name)

            monkeypatch.setattr(main_mod, "SETTINGS", replace(SETTINGS, max_import_mb=1))
            r_over = client.post(
                "/api/import/textbook",
                files={"file": ("pytest_over_1mb.md", io.BytesIO(b"x" * (2 * 1024 * 1024)), "text/markdown")},
                data={"auto_extract": "false"},
            )
            assert r_over.status_code == 400
            assert "1 MB" in r_over.json()["detail"]
    finally:
        for p in created:
            p.unlink(missing_ok=True)


def test_import_dropzone_and_global_drag_drop_guards():
    root = Path(__file__).resolve().parents[1]
    app_js = (root / "frontend" / "app.js").read_text(encoding="utf-8")
    index_html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    styles_css = (root / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert 'window.addEventListener("dragover"' in app_js
    assert 'window.addEventListener("drop"' in app_js
    assert "dropEffect" in app_js
    assert "applySelectedImportFile" in app_js
    assert ".file-dropzone > *" in styles_css
    assert "pointer-events: none" in styles_css
    assert "opt-default-node" not in index_html
    assert "opt-default-node" not in app_js
