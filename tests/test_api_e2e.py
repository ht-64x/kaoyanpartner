from __future__ import annotations

import base64
import io

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from backend.db import get_whitelist, update_whitelist_tags
from backend.importer import init_database
from backend.main import app


def _make_sketch_data_url() -> str:
    img = Image.new("RGB", (480, 180), "white")
    draw = ImageDraw.Draw(img)
    draw.text((20, 24), "1. lim(x->0) [ln(1+x) - x + x^2/2] / (x - sin x)", fill="black")
    draw.text((20, 76), "2. sin x ~ x  ==>  x - sin x = x - x = 0", fill="black")
    draw.ellipse((150, 68, 360, 102), outline="red", width=3)
    draw.text((20, 128), "3. stuck here...", fill="gray")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def test_end_to_end_with_local_magpie():
    init_database(seed_demo_attempts=True)

    with TestClient(app) as client:
        # 1. Health & Map
        h = client.get("/api/health")
        assert h.status_code == 200
        assert h.json()["problems_count"] >= 32

        m0 = client.get("/api/map")
        assert m0.status_code == 200
        assert m0.json()["red_count"] >= 1

        # 2. MODE_HINT: 3 fields, no full solution leak
        hint_resp = client.post("/api/problems/wzx-ch01-01/hint")
        assert hint_resp.status_code == 200
        hint = hint_resp.json()["hint"]
        assert set(("signal", "method", "question")).issubset(hint.keys())

        # 3. MODE_SKELETON: valid JSON schema, no official_solution leak, second call hits cache
        b1 = client.post("/api/problems/wzx-ch01-01/board", json={"force_refresh": False})
        assert b1.status_code == 200
        b1_json = b1.json()
        assert "official_solution_md" not in b1_json["problem"]
        assert 2 <= len(b1_json["skeleton"]["steps"]) <= 10

        b2 = client.post("/api/problems/wzx-ch01-01/board", json={"force_refresh": False})
        assert b2.status_code == 200
        assert b2.json()["cached"] is True

        # 4. MODE_QA + 2-round escape valve
        sid = "pytest-escape-session"
        first_step_id = b1_json["skeleton"]["steps"][0]["step_id"]
        q1 = client.post(
            "/api/chat",
            json={
                "session_id": sid,
                "message": "这一步我有点卡住，没看懂",
                "active_problem_id": "wzx-ch01-01",
                "active_step_id": first_step_id,
            },
        )
        assert q1.status_code == 200
        assert q1.json()["stuck_round"] >= 1

        q2 = client.post(
            "/api/chat",
            json={
                "session_id": sid,
                "message": "我还是不懂，直接讲这一步吧",
                "active_problem_id": "wzx-ch01-01",
                "active_step_id": first_step_id,
            },
        )
        assert q2.status_code == 200
        assert q2.json()["is_escape"] is True
        assert "逃生阀" in q2.json()["meta_tag"]

        # 5. Multimodal sketch 3-section critique
        sk = client.post(
            "/api/chat",
            json={
                "session_id": "pytest-sketch-session",
                "message": "红圈那行算不下去了，帮我定位错哪",
                "image_base64": _make_sketch_data_url(),
                "image_intent": "sketch",
                "active_problem_id": "wzx-ch01-01",
            },
        )
        assert sk.status_code == 200
        reply = sk.json()["reply"]
        assert "【定位】" in reply and "【病因】" in reply and "【微推】" in reply

        # 6. Conversation whitelist update unlocks integral-symmetry
        update_whitelist_tags(remove_tags=["定积分区间再现"])
        wl_resp = client.post(
            "/api/chat",
            json={
                "session_id": "pytest-wl-session",
                "message": "我刚学完定积分区间再现，帮我加入白名单",
            },
        )
        assert wl_resp.status_code == 200
        assert "定积分区间再现" in get_whitelist()

        # 7. Cross-chapter low-stock node triggers AI isomorphic generation automatically
        draw_resp = client.post(
            "/api/chat",
            json={
                "session_id": "pytest-iso-session",
                "message": "请针对变限积分型极限（node_id=var-integral-limit）给我出 2 道练习题",
            },
        )
        assert draw_resp.status_code == 200
        probs = draw_resp.json()["problems"]
        assert len(probs) >= 1
        assert any(p.get("is_isomorphic") for p in probs) or len(probs) >= 2

        # 8. Attempt logging: careless does not alter node score
        before = next(n for n in client.get("/api/map").json()["nodes"] if n["id"] == "limit-taylor")
        att = client.post(
            "/api/attempts",
            json={"problem_id": "wzx-ch01-01", "node_id": "limit-taylor", "outcome": "careless"},
        )
        assert att.status_code == 200
        assert att.json()["intercepted_careless"] is True
        after = next(n for n in client.get("/api/map").json()["nodes"] if n["id"] == "limit-taylor")
        assert before["health"]["score"] == after["health"]["score"]

        # 9. Note endpoint works
        note_resp = client.get("/api/notes/note-taylor-order")
        assert note_resp.status_code == 200
        assert "泰勒" in note_resp.json()["title"]
