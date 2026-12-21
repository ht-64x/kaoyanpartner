from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from backend.config import SETTINGS
from backend.db import get_conn, get_problem
from backend.main import app
from backend.prompts import prepend_persona
from backend.user_settings import get_runtime_settings, save_runtime_settings, settings_file_path


def test_prepend_persona_and_settings_persistence(tmp_path: Path):
    base = "你是助教。"
    assert prepend_persona(base, "") == base
    injected = prepend_persona(base, "冷静毒舌但逻辑严谨")
    assert "冷静毒舌但逻辑严谨" in injected
    assert base in injected

    save_runtime_settings(
        {
            "llm_base_url": "http://127.0.0.1:9999/v1/",
            "llm_model": "custom/model-x",
            "persona_prompt": "简洁学长语气",
            "theme": "dark",
        },
        data_dir=tmp_path,
    )
    loaded = get_runtime_settings(data_dir=tmp_path)
    assert loaded["llm_base_url"] == "http://127.0.0.1:9999/v1"
    assert loaded["llm_model"] == "custom/model-x"
    assert loaded["persona_prompt"] == "简洁学长语气"
    assert loaded["theme"] == "dark"


def test_settings_api_and_live_connection_test():
    orig_fp = settings_file_path()
    had_orig = orig_fp.exists()
    orig_bytes = orig_fp.read_bytes() if had_orig else None

    try:
        with TestClient(app) as client:
            g = client.get("/api/settings")
            assert g.status_code == 200
            assert "llm_base_url" in g.json()

            p = client.put(
                "/api/settings",
                json={"persona_prompt": "说话简短利落，喜欢鼓励", "theme": "dark"},
            )
            assert p.status_code == 200
            assert p.json()["settings"]["theme"] == "dark"
            assert p.json()["settings"]["persona_prompt"] == "说话简短利落，喜欢鼓励"

            t = client.post("/api/settings/test", json={})
            assert t.status_code == 200
            assert t.json()["ok"] is True
            assert t.json()["latency_ms"] >= 0
    finally:
        if had_orig and orig_bytes is not None:
            orig_fp.write_bytes(orig_bytes)
        elif orig_fp.exists():
            orig_fp.unlink()


def test_import_textbook_and_problem_set_apis():
    created_notes: list[Path] = []
    created_imports: list[Path] = []
    created_prob_ids: list[str] = []

    try:
        with TestClient(app) as client:
            # 1. 标准 Markdown 教材笔记直接导入
            md_body = (
                "# 测试导入教材\n\n"
                "## note-pytest-direct | 测试直接注入结论\n"
                "- **标签**: 0/0型极限, 测试注入\n"
                "- **触发特征 / 适用条件**: 看到测试信号词\n"
                "- **核心公式 / 口诀**: $\\lim_{x\\to 0}\\frac{\\sin 2x}{x}=2$\n"
                "- **典型反例**: 忽略系数 2\n"
            ).encode("utf-8")
            r1 = client.post(
                "/api/import/textbook",
                files={"file": ("pytest_direct.md", io.BytesIO(md_body), "text/markdown")},
                data={"auto_extract": "true"},
            )
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["notes_added"] == 1
            assert d1["extracted_via_ai"] is False
            created_notes.append(SETTINGS.notes_dir / "user_pytest_direct.md")

            note_get = client.get("/api/notes/note-pytest-direct")
            assert note_get.status_code == 200
            assert "测试直接注入结论" in note_get.json()["title"]

            # 2. JSONL 套题导入
            pid = "pytest-imp-q01"
            jsonl_line = json.dumps(
                {
                    "id": pid,
                    "source": "测试套题 · #01",
                    "node_id": "limit-taylor",
                    "prereq_tags": ["0/0型极限", "泰勒展开"],
                    "note_ids": ["note-taylor-order"],
                    "stem_md": r"计算 $\lim_{x \to 0} \frac{\sin 2x - 2x}{x^3}$",
                    "stem_image": None,
                    "official_solution_md": r"$-\frac{4}{3}$",
                },
                ensure_ascii=False,
            ) + "\n"
            r2 = client.post(
                "/api/import/problem-set",
                files={"file": ("pytest_set.jsonl", io.BytesIO(jsonl_line.encode("utf-8")), "application/json")},
                data={"default_node_id": "limit-taylor", "auto_tag": "false"},
            )
            assert r2.status_code == 200
            assert r2.json()["problems_imported"] == 1
            created_imports.append(SETTINGS.imports_dir / "user_pytest_set.jsonl")
            created_prob_ids.append(pid)
            assert get_problem(pid) is not None

            # 3. 合成 scan_bundle_v1 zip 套题导入
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("manifest.json", json.dumps({"protocol": "scan_bundle_v1"}))
                zf.writestr(
                    "questions.jsonl",
                    json.dumps(
                        {
                            "id": "p001-01",
                            "q_num": 1,
                            "unit": "测试扫描卷",
                            "stem": r"求 $\lim_{x\to 0}\frac{1-\cos 2x}{x^2}$",
                            "answer": "2",
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                )
            zbuf.seek(0)
            r3 = client.post(
                "/api/import/problem-set",
                files={"file": ("pytest_bundle.zip", zbuf, "application/zip")},
                data={"default_node_id": "equiv-trap", "auto_tag": "false"},
            )
            assert r3.status_code == 200
            assert r3.json()["problems_imported"] == 1
            created_imports.append(SETTINGS.imports_dir / "user_pytest_bundle.jsonl")
            created_prob_ids.append("user_pytest_bundle-p001-01")
    finally:
        for p in created_notes:
            p.unlink(missing_ok=True)
        for p in created_imports:
            p.unlink(missing_ok=True)
        if created_prob_ids:
            with get_conn() as conn:
                for pid in created_prob_ids:
                    conn.execute("DELETE FROM problems WHERE id = ?", (pid,))


def test_import_real_pdf_textbook_and_problem_set():
    import fitz

    created_notes: list[Path] = []
    created_imports: list[Path] = []
    created_prob_ids: list[str] = []

    def _make_pdf_bytes(text: str) -> bytes:
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((50, 72), text, fontsize=12)
        out = doc.tobytes()
        doc.close()
        return out

    try:
        with TestClient(app) as client:
            # 1. Text PDF textbook import (AI extracts structured notes)
            tb_pdf = _make_pdf_bytes(
                "Taylor expansion limit rule: when x->0 and cancellation occurs in 0/0 form, "
                "expand numerator and denominator to the same lowest nonzero order. "
                "For example: sin(x) = x - x^3/6 + o(x^3), tan(x) = x + x^3/3 + o(x^3). "
                "Counterexample: replacing tan(x)-sin(x) by x-x=0 loses the x^3/2 term."
            )
            r_tb = client.post(
                "/api/import/textbook",
                files={"file": ("pytest_tb.pdf", io.BytesIO(tb_pdf), "application/pdf")},
                data={"auto_extract": "true"},
            )
            assert r_tb.status_code == 200
            assert r_tb.json()["notes_added"] >= 1
            created_notes.append(SETTINGS.notes_dir / "user_pytest_tb.md")

            # 2. Text PDF problem set import (concurrent AI auto-tag)
            ps_pdf = _make_pdf_bytes(
                "1. Compute lim_{x->0} (sin(x) - x) / x^3.\n"
                "2. Compute lim_{x->0} (ln(1+x) - x) / x^2.\n"
            )
            r_ps = client.post(
                "/api/import/problem-set",
                files={"file": ("pytest_ps.pdf", io.BytesIO(ps_pdf), "application/pdf")},
                data={"default_node_id": "limit-taylor", "auto_tag": "true", "pdf_mode": "auto"},
            )
            assert r_ps.status_code == 200
            assert r_ps.json()["problems_imported"] == 2
            created_imports.append(SETTINGS.imports_dir / "user_pytest_ps.jsonl")
            created_prob_ids.extend(r_ps.json()["sample_ids"])
    finally:
        for p in created_notes:
            p.unlink(missing_ok=True)
        for p in created_imports:
            p.unlink(missing_ok=True)
        if created_prob_ids:
            with get_conn() as conn:
                for pid in created_prob_ids:
                    conn.execute("DELETE FROM problems WHERE id = ?", (pid,))


def test_chat_session_persistence_and_delete():
    import uuid

    sid = f"pytest-persist-{uuid.uuid4().hex[:6]}"
    with TestClient(app) as client:
        r = client.post(
            "/api/chat",
            json={"session_id": sid, "message": "你好，记住这次测试对话"},
        )
        assert r.status_code == 200

        ls = client.get("/api/sessions")
        assert ls.status_code == 200
        assert any(s["id"] == sid for s in ls.json()["sessions"])

        detail = client.get(f"/api/sessions/{sid}")
        assert detail.status_code == 200
        msgs = detail.json()["messages"]
        assert len(msgs) >= 2
        assert msgs[0]["role"] == "user"
        assert "记住这次测试对话" in msgs[0]["content"]
        assert msgs[1]["role"] == "assistant"

        d = client.delete(f"/api/sessions/{sid}")
        assert d.status_code == 200
        assert d.json()["ok"] is True
        assert client.get(f"/api/sessions/{sid}").status_code == 404


def test_models_list_and_dynamic_error_map_growth(tmp_path: Path):
    from backend.db import ensure_knowledge_node, get_map_snapshot, insert_problem, record_attempt_log
    from backend.importer import init_database

    # 1. 可用模型列表接口
    with TestClient(app) as client:
        r = client.post("/api/settings/models", json={})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert len(data["models"]) >= 1
        assert any("deepseek" in m["id"].lower() for m in data["models"])

    # 2. 错点地图默认清空态为空，且可随新知识点动态生长
    db_file = tmp_path / "dyn.db"
    init_database(db_path=db_file, seed_demo_attempts=False)
    empty_snap = get_map_snapshot(db_path=db_file)
    assert empty_snap["nodes"] == []
    assert empty_snap["red_count"] == 0

    new_node = ensure_knowledge_node(
        "double-integral-order",
        "二重积分 · 交换积分次序",
        chapter_id="ch05",
        chapter_label="第 5 章",
        prereq_tags=["二重积分"],
        db_path=db_file,
    )
    insert_problem(
        {
            "id": "dyn-q1",
            "source": "测试新章",
            "node_id": new_node["id"],
            "prereq_tags": ["二重积分"],
            "note_ids": [],
            "stem_md": "交换积分次序",
            "official_solution_md": "答案略",
        },
        db_path=db_file,
    )
    # 尚未产生有效记录前不出现在错点地图
    assert get_map_snapshot(db_path=db_file)["nodes"] == []

    record_attempt_log("dyn-q1", new_node["id"], "bad", "思路转化卡壳", "画错积分区域", db_path=db_file)
    grown = get_map_snapshot(db_path=db_file)
    assert len(grown["nodes"]) == 1
    assert grown["nodes"][0]["id"] == "double-integral-order"
    assert grown["nodes"][0]["chapter_label"] == "第 5 章"
