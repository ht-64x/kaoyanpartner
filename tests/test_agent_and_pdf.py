from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.config import SETTINGS
from backend.db import get_conn, get_problem
from backend.importer import init_database
from backend.main import app
from backend.pdf_exporter import export_problems_to_pdf


def test_pdf_exporter_styles_offline_katex():
    init_database(seed_demo_attempts=True)
    probs = [
        get_problem("wzx-ch01-01", include_official=True),
        get_problem("wzx-ch01-02", include_official=True),
        get_problem("wzx-ch03-01", include_official=True),
    ]
    probs = [p for p in probs if p is not None]

    for style in ("worksheet", "handout", "blind_test"):
        meta = export_problems_to_pdf(
            probs,
            title=f"测试_{style}",
            style=style,
            blind_mode=(style == "blind_test"),
            include_notes=(style == "handout"),
            include_answers=True,
        )
        pdf_path = Path(meta["abs_path"])
        assert pdf_path.exists()
        assert pdf_path.read_bytes()[:5] == b"%PDF-"
        assert meta["size_kb"] > 10
        assert meta["problem_count"] == 3


def test_agent_real_record_attempt_and_multistep_pdf():
    init_database(seed_demo_attempts=True)
    with TestClient(app) as client:
        # 1. 记录测试前 wzx-ch01-05 的 attempt_logs 条数
        with get_conn() as conn:
            before_cnt = conn.execute(
                "SELECT COUNT(*) FROM attempt_logs WHERE problem_id = ?", ("wzx-ch01-05",)
            ).fetchone()[0]

        # 确保板书骨架存在
        b = client.post("/api/problems/wzx-ch01-05/board", json={"force_refresh": False})
        assert b.status_code == 200
        step_id = b.json()["skeleton"]["steps"][0]["step_id"]

        # 2. 在单步聚焦态下发送“能帮我把这道题加入错点地图吗” -> 必须真实写库！
        import uuid

        unique_sid = f"pytest-agent-record-{uuid.uuid4().hex[:6]}"
        rec_resp = client.post(
            "/api/chat",
            json={
                "session_id": unique_sid,
                "message": "帮我把这道题加入错点地图，我卡在展开阶数没对齐",
                "active_problem_id": "wzx-ch01-05",
                "active_step_id": step_id,
            },
        )
        assert rec_resp.status_code == 200
        rec_data = rec_resp.json()
        assert "record_attempt" in rec_data["executed_tools"]
        assert len(rec_data["recorded_attempts"]) >= 1

        with get_conn() as conn:
            after_cnt = conn.execute(
                "SELECT COUNT(*) FROM attempt_logs WHERE problem_id = ?", ("wzx-ch01-05",)
            ).fetchone()[0]
        assert after_cnt == before_cnt + 1

        # 3. 复合多步 Agent 指令：查薄弱错点并导出可打印 PDF
        pdf_resp = client.post(
            "/api/chat",
            json={
                "session_id": "pytest-agent-pdf",
                "message": "查一下我当前的薄弱错点，再帮我出 4 道泰勒和等价无穷小的练习题导出可打印 PDF，附上答案解析",
            },
        )
        assert pdf_resp.status_code == 200
        pdf_data = pdf_resp.json()
        assert "export_pdf_worksheet" in pdf_data["executed_tools"]
        assert len(pdf_data["pdf_exports"]) >= 1
        pdf_meta = pdf_data["pdf_exports"][0]
        assert pdf_meta["problem_count"] == 4

        # 4. 下载与预览端点校验（含中文文件名）
        dl = client.get(pdf_meta["download_url"])
        assert dl.status_code == 200
        assert dl.headers["content-type"].startswith("application/pdf")
        assert dl.content[:5] == b"%PDF-"

        inline = client.get(pdf_meta["preview_url"])
        assert inline.status_code == 200
        assert "inline" in inline.headers.get("content-disposition", "")

        # 5. 列表接口校验
        ls = client.get("/api/exports")
        assert ls.status_code == 200
        assert any(x["filename"] == pdf_meta["filename"] for x in ls.json()["exports"])

        # 6. 路径穿越防护
        bad = client.get("/api/exports/..%5Ckaoyan.db")
        assert bad.status_code in (400, 404)
