from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import agent as agent_mod
from backend import llm_client as llm_mod
from backend.db import (
    backup_database,
    delete_problem,
    get_conn,
    get_problem,
    insert_problem,
    query_eligible_problems,
    record_attempt_log,
    save_problem_hint,
    save_problem_skeleton,
    update_problem,
    update_whitelist_tags,
)
from backend.importer import init_database
from backend.main import _save_base64_image, app
from backend.material_importer import import_textbook_material, render_pdf_pages_multiprocess
from backend.pdf_exporter import _md_to_print_html


def test_parse_json_with_latex_repair_preserves_ambiguous_commands_and_newlines():
    """P0-4: \\frac/\\tan/\\right/\\beta/\\neq/\\underline must NOT become control chars or crash on mixed \\\\."""
    raw1 = r'{"key_formula": "\frac{1}{2} + \tan x + \right) + \beta + \neq 0 + \underline{a}"}'
    parsed1 = llm_mod.parse_json_with_latex_repair(raw1)
    val1 = parsed1["key_formula"]
    assert "\x0c" not in val1 and "\x08" not in val1 and "\t" not in val1 and "\r" not in val1 and "\n" not in val1
    assert r"\frac{1}{2}" in val1
    assert r"\tan x" in val1
    assert r"\right)" in val1
    assert r"\beta" in val1
    assert r"\neq 0" in val1
    assert r"\underline{a}" in val1

    raw2 = r'{"k": "\begin{aligned} x &= 1 \\ y &= \frac{1}{2} \end{aligned}", "msg": "第一行\nNext line"}'
    parsed2 = llm_mod.parse_json_with_latex_repair(raw2)
    assert r"\begin{aligned}" in parsed2["k"]
    assert r"\frac{1}{2}" in parsed2["k"]
    assert r"\end{aligned}" in parsed2["k"]
    assert parsed2["msg"] == "第一行\nNext line"


def test_malformed_tool_args_do_not_wipe_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0-2: Truncated/invalid JSON tool arguments must NEVER default to {} and wipe attempts."""
    db_file = tmp_path / "malformed.db"
    init_database(db_path=db_file, seed_demo_attempts=False)
    record_attempt_log("wzx-ch01-01", "limit-taylor", "bad", "思路转化卡壳", "留存记录", db_path=db_file)

    # 1. Direct execution with missing scope must reject rather than defaulting to "all"
    se: dict[str, Any] = {
        "problems": [],
        "problem_only": False,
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
    res_missing = asyncio.run(
        agent_mod._execute_tool_call(
            "delete_or_clear_attempts",
            {},
            session_id="s-malformed",
            active_problem=None,
            recent_problem_ids=[],
            blind_mode_default=False,
            side_effects=se,
        )
    )
    assert res_missing["ok"] is False
    assert "scope" in res_missing["error"]

    # 2. Full ReAct loop with truncated JSON must NOT execute _execute_tool_call
    called = {"exec": 0}
    real_exec = agent_mod._execute_tool_call

    async def _spy_exec(*a, **kw):
        called["exec"] += 1
        return await real_exec(*a, **kw)

    turns = iter(
        [
            {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_bad_1",
                        "type": "function",
                        "function": {"name": "delete_or_clear_attempts", "arguments": '{"scope": "node", "node_id": '},
                    }
                ],
            },
            {"content": "抱歉，刚才参数截断了，我没有删除任何记录。", "tool_calls": []},
        ]
    )

    async def _fake_chat_with_tools(*_a, **_kw):
        return next(turns)

    monkeypatch.setattr(agent_mod, "_execute_tool_call", _spy_exec)
    monkeypatch.setattr(agent_mod.llm_client, "chat_with_tools", _fake_chat_with_tools)

    out = asyncio.run(agent_mod.handle_chat(session_id="s-malformed-loop", message="删掉单条记录"))
    assert called["exec"] == 0
    assert "delete_or_clear_attempts" not in out["executed_tools"]
    assert "没有删除" in out["reply"]


def test_dsml_markup_leak_is_intercepted_and_never_shown(monkeypatch: pytest.MonkeyPatch):
    """P0-3: Raw <｜｜DSML｜｜ calls> text emitted by DeepSeek must be retried/stripped and never reach UI."""
    responses = iter(
        [
            {
                "content": (
                    '<｜｜DSML｜｜ calls>\n'
                    '<｜｜DSML｜｜ invoke name="search_problems">\n'
                    '<｜｜DSML｜｜ parameter name="keyword" string="true">张宇 收敛</｜｜DSML｜｜ parameter>\n'
                    '</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>'
                ),
                "tool_calls": [],
            },
            {"content": "已为你找到张宇数列收敛性判定题目。", "tool_calls": []},
        ]
    )

    async def _fake_chat_with_tools(*_a, **_kw):
        return next(responses)

    monkeypatch.setattr(agent_mod.llm_client, "chat_with_tools", _fake_chat_with_tools)
    res = asyncio.run(agent_mod.handle_chat(session_id="s-dsml-retry", message="有张宇的收敛题吗"))
    assert "DSML" not in res["reply"]
    assert "张宇" in res["reply"]

    # Even if model leaks DSML on every retry, final output must strip it completely
    async def _always_dsml(*_a, **_kw):
        return {"content": "<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name=\"x\"></｜｜DSML｜｜ calls>", "tool_calls": []}

    monkeypatch.setattr(agent_mod.llm_client, "chat_with_tools", _always_dsml)
    res2 = asyncio.run(agent_mod.handle_chat(session_id="s-dsml-always", message="搜一下"))
    assert "DSML" not in res2["reply"]
    assert res2["reply"].strip() != ""


def test_whitelist_synonym_normalization_and_multiword_source_search(tmp_path: Path):
    """P0-1 + P1-4: AI tag synonyms match canonical whitelist without letting unrelated topics slip through."""
    db_file = tmp_path / "syn.db"
    init_database(db_path=db_file, imports_dir=tmp_path / "empty", seed_demo_attempts=False)
    update_whitelist_tags(add_tags=["变限积分求导", "定积分计算", "单调有界"], db_path=db_file)

    insert_problem(
        {
            "id": "zy-conv-01",
            "source": "27张宇1000题数一【试题册】 · 第2章 数列极限 · #4",
            "node_id": "limit-seq-monotone",
            "prereq_tags": ["单调有界准则", "变限积分"],
            "note_ids": [],
            "stem_md": "证明递推数列收敛并求其极限。",
            "official_solution_md": "略",
        },
        db_path=db_file,
    )
    insert_problem(
        {
            "id": "zy-blocked-01",
            "source": "27张宇1000题数一【试题册】 · 第5章 反常积分 · #9",
            "node_id": "integral-symmetry",
            "prereq_tags": ["反常定积分计算"],
            "note_ids": [],
            "stem_md": "判别反常积分收敛性。",
            "official_solution_md": "略",
        },
        db_path=db_file,
    )
    insert_problem(
        {
            "id": "wzx-conv-01",
            "source": "武忠祥严选题 · 第1章 #16",
            "node_id": "limit-seq-monotone",
            "prereq_tags": ["单调有界"],
            "note_ids": [],
            "stem_md": "证明数列收敛。",
            "official_solution_md": "略",
        },
        db_path=db_file,
    )

    q = query_eligible_problems(topic="张宇 收敛", count=10, db_path=db_file)
    ids = [p["id"] for p in q["problems"]]
    assert "zy-conv-01" in ids
    assert ids[0] == "zy-conv-01"  # All-token match (source "张宇" + stem "收敛") ranked first!
    assert "zy-blocked-01" not in ids  # "反常定积分计算" must NOT bypass "定积分计算"!
    assert "反常定积分计算" in q["blocked_missing_tags"]
    assert q["blocked_count"] >= 1


def test_cold_restart_does_not_resurrect_deleted_or_overwrite_edited_problems(tmp_path: Path):
    """P0-5: init_database() on unchanged JSONLs must preserve deletions and user edits."""
    db_file = tmp_path / "persist_edit.db"
    imp_dir = tmp_path / "imports"
    imp_dir.mkdir()
    j1 = imp_dir / "pack1.jsonl"
    j1.write_text(
        json.dumps(
            {
                "id": "p-keep",
                "source": "原来源",
                "node_id": "limit-taylor",
                "prereq_tags": ["0/0型极限"],
                "note_ids": [],
                "stem_md": "原题干 A",
                "official_solution_md": "原解析 A",
            },
            ensure_ascii=False,
        )
        + "\n"
        + json.dumps(
            {
                "id": "p-delete",
                "source": "待删题",
                "node_id": "limit-taylor",
                "prereq_tags": ["0/0型极限"],
                "note_ids": [],
                "stem_md": "原题干 B",
                "official_solution_md": "原解析 B",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    init_database(db_path=db_file, imports_dir=imp_dir, seed_demo_attempts=False)
    assert get_problem("p-keep", db_path=db_file) is not None
    assert get_problem("p-delete", db_path=db_file) is not None

    # User edits one problem and deletes the other
    save_problem_hint("p-keep", {"signal": "old", "method": "old", "question": "old"}, db_path=db_file)
    save_problem_skeleton("p-keep", {"steps": [{"step_id": "s1", "title": "old", "goal": "", "key_formula": "", "basis": ""}]}, db_path=db_file)
    update_problem("p-keep", stem_md="用户订正后的题干 A2", db_path=db_file)
    # P2: editing stem_md must automatically invalidate stale hint/skeleton cache!
    updated = get_problem("p-keep", include_official=True, db_path=db_file)
    assert updated is not None
    assert updated.get("hint_json") is None and updated.get("skeleton_json") is None

    delete_problem("p-delete", db_path=db_file)
    assert get_problem("p-delete", db_path=db_file) is None

    # Cold restart: must NOT resurrect p-delete or revert p-keep
    res = init_database(db_path=db_file, imports_dir=imp_dir, seed_demo_attempts=False)
    assert res["skipped_jsonl_files"] == 1
    assert get_problem("p-delete", db_path=db_file) is None
    after = get_problem("p-keep", db_path=db_file)
    assert after is not None and after["stem_md"] == "用户订正后的题干 A2"


def test_cors_blocks_external_origin_and_allows_localhost():
    """P0-6: Untrusted web origins must not receive Access-Control-Allow-Origin or credentials."""
    with TestClient(app) as client:
        r_evil = client.get("/api/health", headers={"Origin": "https://evil.example"})
        assert r_evil.status_code == 200
        assert "access-control-allow-origin" not in {k.lower() for k in r_evil.headers.keys()}
        assert r_evil.headers.get("access-control-allow-credentials", "").lower() != "true"

        r_local = client.get("/api/health", headers={"Origin": "http://127.0.0.1:18321"})
        assert r_local.status_code == 200
        assert r_local.headers.get("access-control-allow-origin") == "http://127.0.0.1:18321"
        assert r_local.headers.get("access-control-allow-credentials", "").lower() != "true"


def test_backup_database_force_preserves_same_day_snapshots(tmp_path: Path):
    """P1-1: Repeated force=True backups on the same day must not overwrite earlier snapshots."""
    db_file = tmp_path / "src.db"
    bak_dir = tmp_path / "backups"
    init_database(db_path=db_file, imports_dir=tmp_path / "empty", seed_demo_attempts=False)

    b1 = backup_database(db_path=db_file, backup_dir=bak_dir, force=True)
    b2 = backup_database(db_path=db_file, backup_dir=bak_dir, force=True)
    assert b1 is not None and b2 is not None
    assert b1 != b2
    assert b1.exists() and b2.exists()


def test_llm_post_completion_falls_back_on_timeout_and_bumps_medium_tokens(monkeypatch: pytest.MonkeyPatch):
    """P1-2 + P1-3: medium effort gets >=1600 max_tokens; timeout falls back to next candidate."""
    seen_payloads: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "fallback ok"}}]}

    class _FakeAsyncClient:
        async def post(self, _url, json=None, **_kw):
            seen_payloads.append(dict(json or {}))
            if "reasoning_effort" in (json or {}):
                raise httpx.ReadTimeout("simulated timeout on reasoning candidate")
            return _FakeResp()

    client = llm_mod.LLMClient(base_url="http://127.0.0.1:9999/v1", api_key="k", model="m")
    monkeypatch.setattr(client, "_effective_reasoning_effort", lambda: "medium")

    data = asyncio.run(
        client._post_completion(
            {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 500},
            client=_FakeAsyncClient(),  # type: ignore[arg-type]
        )
    )
    assert data["choices"][0]["message"]["content"] == "fallback ok"
    assert len(seen_payloads) >= 3  # 2 retries on candidate 0 + 1 success on candidate 1
    assert seen_payloads[0]["reasoning_effort"] == "medium"
    assert seen_payloads[0]["max_tokens"] >= 1600
    assert "reasoning_effort" not in seen_payloads[-1]


def test_material_importer_hybrid_page_render_and_chinese_filename_isolation(tmp_path: Path):
    """P1-7 + P1-8: Hybrid 60-char PDF pages render images; pure-Chinese PDFs get distinct note IDs."""
    import pymupdf

    pdf_a = tmp_path / "高等数学上册.pdf"
    pdf_b = tmp_path / "线性代数基础.pdf"
    for p, txt in (
        (pdf_a, "Chapter 1 Limit Formula Summary: lim_{x->0} sin(x)/x = 1 (hybrid page 65ch)"),
        (pdf_b, "Chapter 2 Matrix Rank Theorem: r(AB) <= min(r(A), r(B)) (hybrid page 65ch)"),
    ):
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((50, 72), txt, fontsize=12)
        doc.save(str(p))
        doc.close()

    # Hybrid page (~75 chars, between 40 and 100) MUST now be rendered for vision OCR!
    pages, _w = render_pdf_pages_multiprocess(pdf_a, tmp_path / "render_out", workers=1, render_all=False)
    assert len(pages) == 1
    assert pages[0]["is_scanned"] is True
    assert pages[0]["image"] is not None and Path(pages[0]["image"]).exists()

    # Pure-Chinese filenames must not collide on note IDs & must respect custom notes_dir
    notes_dir = tmp_path / "custom_notes"
    r1 = asyncio.run(
        import_textbook_material(pdf_a.name, file_path=pdf_a, auto_extract=False, notes_dir=notes_dir)
    )
    r2 = asyncio.run(
        import_textbook_material(pdf_b.name, file_path=pdf_b, auto_extract=False, notes_dir=notes_dir)
    )
    assert r1["notes_added"] == 1 and r2["notes_added"] == 1
    assert r2["total_notes_count"] == 2  # Distinct IDs, zero overwrite!


def test_base64_image_validation_and_print_html_code_protection():
    """P2: Reject non-image base64 payloads; protect backtick code before math in PDF HTML."""
    bad_b64 = base64.b64encode(b"not-an-image-payload").decode("ascii")
    with pytest.raises(ValueError):
        _save_base64_image(f"data:image/png;base64,{bad_b64}")

    # Valid tiny PNG succeeds
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buf, format="PNG")
    good_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    rel = _save_base64_image(f"data:image/png;base64,{good_b64}")
    try:
        assert rel.startswith("sketches/sketch_")
    finally:
        from backend.config import SETTINGS

        (SETTINGS.images_dir / rel).unlink(missing_ok=True)

    # PDF print HTML protects inline code `$a$` from math extraction
    html_out = _md_to_print_html("代码示例 `$a$` 与公式 $x^2$")
    assert "<code>$a$</code>" in html_out
    assert "$x^2$" in html_out


def test_bypass_step_qa_and_problem_only_edge_cases():
    """P2: Fix false positives and false negatives in step-QA bypass and problem-only guards."""
    assert agent_mod._should_bypass_step_qa("如果把题目里的 sin x 改成 cos x 会怎样？") is False
    assert agent_mod._should_bypass_step_qa("能不能换一个求极限的模式来理解？") is False
    assert agent_mod._should_bypass_step_qa("把刚才那个题删了") is True
    assert agent_mod._should_bypass_step_qa("把主题调暗") is True
    assert agent_mod._should_bypass_step_qa("展开原版解析") is True

    assert agent_mod._wants_problem_only("先别剧透，我自己做") is True
    assert agent_mod._wants_problem_only("来两道极限题，无答案") is True
    assert agent_mod._wants_problem_only("这一步可以不要用提示里的等价替换吗？") is False
