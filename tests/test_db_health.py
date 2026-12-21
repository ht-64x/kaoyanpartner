from __future__ import annotations

import sqlite3
from pathlib import Path

from backend.db import (
    backup_database,
    ensure_schema,
    evaluate_node_health,
    get_problem,
    get_whitelist,
    query_eligible_problems,
    record_attempt_log,
    save_problem_skeleton,
    update_whitelist_tags,
)
from backend.importer import import_jsonl, init_database


def test_sliding_window_cold_start_and_careless_filter():
    # 冷启动保护：<3 题
    h0 = evaluate_node_health([])
    assert h0["bucket"] == "cold"
    assert h0["display_pct"] == "0/3"
    assert h0["score"] is None

    # 纯粗心被剔除，不计入样本数
    h_careless = evaluate_node_health([
        {"outcome": "bad"},
        {"outcome": "careless"},
        {"outcome": "careless"},
        {"outcome": "warn"},
    ])
    assert h_careless["bucket"] == "cold"
    assert h_careless["display_pct"] == "2/3"
    assert h_careless["careless_ignored"] == 2

    # 满 3 题正式亮灯：bad, bad, warn -> (10 + 10 + 55) / 3 = 25 (red)
    h_red = evaluate_node_health([
        {"outcome": "bad", "stuck_stage": "思路转化卡壳", "one_line_reason": "误用等价"},
        {"outcome": "bad", "stuck_stage": "思路转化卡壳"},
        {"outcome": "warn"},
    ])
    assert h_red["bucket"] == "red"
    assert h_red["score"] == 25
    assert h_red["stuck_stage"] == "思路转化卡壳"
    assert h_red["death_cause"] == "误用等价"

    # 滑动窗口只取近 5 次有效记录，旧账滑出
    attempts = [
        {"outcome": "bad"},
        {"outcome": "bad"},
        {"outcome": "bad"},
        {"outcome": "ok"},
        {"outcome": "ok"},
        {"outcome": "ok"},
        {"outcome": "ok"},
        {"outcome": "ok"},
    ]
    h_green = evaluate_node_health(attempts)
    assert h_green["bucket"] == "green"
    assert h_green["score"] == 100
    assert len(h_green["recent"]) == 5

    # ok + is_overtime=1 自动降档为 warn (55)
    h_amber = evaluate_node_health([
        {"outcome": "ok", "is_overtime": 1},
        {"outcome": "ok", "is_overtime": 1},
        {"outcome": "ok", "is_overtime": 0},
    ])
    assert h_amber["bucket"] == "amber"
    assert h_amber["score"] == round((55 + 55 + 100) / 3)


def test_whitelist_strict_filter_and_idempotent_import(tmp_path: Path):
    db_file = tmp_path / "test.db"
    init_database(db_path=db_file, seed_demo_attempts=False)

    # 默认白名单不包含“定积分区间再现”，应拦截 integral-symmetry
    wl = get_whitelist(db_file)
    assert "定积分区间再现" not in wl

    blocked = query_eligible_problems(node_id="integral-symmetry", count=3, db_path=db_file)
    assert blocked["problems"] == []
    assert "定积分区间再现" in blocked["blocked_missing_tags"]

    # 加入白名单后应立即可抽到 2 题
    update_whitelist_tags(add_tags=["定积分区间再现"], db_path=db_file)
    unlocked = query_eligible_problems(node_id="integral-symmetry", count=3, db_path=db_file)
    assert len(unlocked["problems"]) == 2

    # 幂等重导不覆盖已缓存的 skeleton_json
    save_problem_skeleton("wzx-ch01-01", {"steps": [{"step_id": "s1", "title": "cached"}]}, db_path=db_file)
    import_jsonl(Path("data/imports/ch01_limit.jsonl"), db_path=db_file)
    prob = get_problem("wzx-ch01-01", include_official=True, db_path=db_file)
    assert prob is not None
    assert "cached" in (prob["skeleton_json"] or "")


def test_record_attempt_careless_and_backup(tmp_path: Path):
    db_file = tmp_path / "test.db"
    backup_dir = tmp_path / "backups"
    init_database(db_path=db_file, seed_demo_attempts=False)

    res = record_attempt_log(
        problem_id="wzx-ch01-01",
        node_id="limit-taylor",
        outcome="careless",
        stuck_stage="审题/边界陷阱",
        one_line_reason="抄错正负号",
        db_path=db_file,
    )
    assert res["intercepted_careless"] is True
    assert res["health"]["bucket"] == "cold"
    assert res["health"]["display_pct"] == "0/3"

    ensure_schema(db_file)
    dest = backup_database(db_path=db_file, backup_dir=backup_dir, force=True)
    assert dest is not None and dest.exists()
    with sqlite3.connect(str(dest)) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM problems").fetchone()[0]
    assert cnt >= 30
