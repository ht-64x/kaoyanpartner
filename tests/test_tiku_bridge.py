from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from PIL import Image

from backend.db import get_problem
from backend.importer import init_database
from backend.tiku_bridge import convert_bundle_to_jsonl


def test_convert_synthetic_scan_bundle(tmp_path: Path):
    bundle_zip = tmp_path / "bundle_demo.zip"
    img_buf = io.BytesIO()
    Image.new("RGB", (200, 80), "white").save(img_buf, format="PNG")
    img_bytes = img_buf.getvalue()

    q1 = {
        "id": "p001-050",
        "q_num": 1,
        "unit": "严选题测试卷",
        "stem": r"计算极限 $\lim_{x \to 0} \frac{\tan x - x}{x^3}$",
        "answer": r"$\frac{1}{3}$",
        "fallback_path": "fallbacks/demo/p001-050.png",
    }
    q2 = {
        "id": "p001-200",
        "q_num": 2,
        "unit": "严选题测试卷",
        "stem": r"计算变限积分极限 $\lim_{x \to 0} \frac{\int_0^x (x-t)\sin t\,dt}{x^3}$",
        "answer": "",
        "snap_path": "snaps/demo/p001-200.png",
    }

    with zipfile.ZipFile(bundle_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"protocol": "scan_bundle_v1"}))
        zf.writestr("questions.jsonl", json.dumps(q1, ensure_ascii=False) + "\n" + json.dumps(q2, ensure_ascii=False) + "\n")
        zf.writestr("assets/fallbacks/demo/p001-050.png", img_bytes)
        zf.writestr("assets/snaps/demo/p001-200.png", img_bytes)

    db_file = tmp_path / "bridge_test.db"
    init_database(db_path=db_file, imports_dir=tmp_path / "empty_imports", seed_demo_attempts=False)
    out_jsonl = tmp_path / "demo.jsonl"
    img_dir = tmp_path / "problems_imgs"

    res = convert_bundle_to_jsonl(
        bundle_zip,
        prefix="demo",
        out_jsonl=out_jsonl,
        problems_img_dir=img_dir,
        db_path=db_file,
        auto_tag=False,
        import_to_db=True,
    )

    assert res["questions_count"] == 2
    assert res["copied_images"] == 2
    assert res["imported_count"] == 2
    assert out_jsonl.exists()

    p1 = get_problem("demo-p001-050", include_official=True, db_path=db_file)
    p2 = get_problem("demo-p001-200", include_official=True, db_path=db_file)
    assert p1 is not None and p1["stem_image"] == "problems/demo/demo-p001-050.png"
    assert p2 is not None and p2["node_id"] == "var-integral-limit"
    assert (img_dir / "demo" / "demo-p001-050.png").exists()
