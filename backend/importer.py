from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from backend.config import SETTINGS
from backend.db import (
    ensure_knowledge_node,
    ensure_schema,
    get_conn,
    insert_problem,
    list_nodes,
    record_attempt_log,
    update_whitelist_tags,
)

CHAPTER_META: dict[str, dict[str, str]] = {
    "ch01": {"num": "第 1 章", "name": "极限与连续"},
    "ch02": {"num": "第 2 章", "name": "导数与中值定理"},
    "ch03": {"num": "第 3 章", "name": "一元积分学（含跨章综合）"},
}

# 全科固定细分题型树枚举（禁止 AI 自由造词）
FIXED_NODES: list[dict[str, Any]] = [
    {
        "id": "limit-taylor",
        "chapter_id": "ch01",
        "chapter_label": "第 1 章",
        "is_cross": 0,
        "name": "0/0型极限 · 泰勒阶数对齐",
        "note_ids": ["note-taylor-order", "note-equiv-rule"],
        "prereq_tags": ["0/0型极限", "泰勒展开"],
        "sort_order": 10,
    },
    {
        "id": "equiv-trap",
        "chapter_id": "ch01",
        "chapter_label": "第 1 章",
        "is_cross": 0,
        "name": "等价无穷小 · 边界陷阱",
        "note_ids": ["note-equiv-rule", "note-exp-factor"],
        "prereq_tags": ["0/0型极限", "等价无穷小"],
        "sort_order": 20,
    },
    {
        "id": "limit-one-inf",
        "chapter_id": "ch01",
        "chapter_label": "第 1 章",
        "is_cross": 0,
        "name": "1^∞型未定式 · 幂指转化",
        "note_ids": ["note-one-inf", "note-taylor-order"],
        "prereq_tags": ["1^∞型极限"],
        "sort_order": 30,
    },
    {
        "id": "limit-seq-monotone",
        "chapter_id": "ch01",
        "chapter_label": "第 1 章",
        "is_cross": 0,
        "name": "数列极限 · 单调有界与夹逼",
        "note_ids": ["note-squeeze-monotone"],
        "prereq_tags": ["数列极限"],
        "sort_order": 40,
    },
    {
        "id": "limit-param-inv",
        "chapter_id": "ch01",
        "chapter_label": "第 1 章",
        "is_cross": 0,
        "name": "含参极限与无穷小阶数",
        "note_ids": ["note-infinitesimal-order", "note-taylor-order"],
        "prereq_tags": ["0/0型极限", "泰勒展开", "含参极限"],
        "sort_order": 50,
    },
    {
        "id": "lopital-basic",
        "chapter_id": "ch02",
        "chapter_label": "第 2 章",
        "is_cross": 0,
        "name": "洛必达法则常规化简",
        "note_ids": ["note-lopital-cond"],
        "prereq_tags": ["0/0型极限", "洛必达法则"],
        "sort_order": 60,
    },
    {
        "id": "mvt-aux",
        "chapter_id": "ch02",
        "chapter_label": "第 2 章",
        "is_cross": 0,
        "name": "微分中值定理 · 辅助函数",
        "note_ids": ["note-mvt-aux", "note-taylor-mvt"],
        "prereq_tags": ["微分中值定理", "辅助函数"],
        "sort_order": 70,
    },
    {
        "id": "deriv-def-piecewise",
        "chapter_id": "ch02",
        "chapter_label": "第 2 章",
        "is_cross": 0,
        "name": "导数定义与分段点判导",
        "note_ids": ["note-deriv-def"],
        "prereq_tags": ["导数定义"],
        "sort_order": 80,
    },
    {
        "id": "var-integral-limit",
        "chapter_id": "ch03",
        "chapter_label": "跨第 1+3 章",
        "is_cross": 1,
        "name": "变限积分型极限（跨章综合）",
        "note_ids": ["note-var-int-split", "note-lopital-cond", "note-taylor-order"],
        "prereq_tags": ["0/0型极限", "变限积分求导", "洛必达法则"],
        "sort_order": 90,
    },
    {
        "id": "integral-symmetry",
        "chapter_id": "ch03",
        "chapter_label": "第 3 章",
        "is_cross": 0,
        "name": "定积分区间再现与对称消元",
        "note_ids": ["note-integral-symmetry"],
        "prereq_tags": ["定积分计算", "定积分区间再现"],
        "sort_order": 100,
    },
]

# 默认已学白名单（刻意留出“定积分区间再现”“泰勒中值定理”用于验证防超纲拦截与对话更新白名单）
DEFAULT_WHITELIST: list[str] = [
    "0/0型极限",
    "等价无穷小",
    "泰勒展开",
    "1^∞型极限",
    "数列极限",
    "单调有界",
    "夹逼准则",
    "含参极限",
    "无穷小阶数",
    "洛必达法则",
    "微分中值定理",
    "辅助函数",
    "导数定义",
    "分段函数",
    "变限积分求导",
    "定积分计算",
]

# 可选演示用初始练习记录（贴合方案.md 的四态体验）
DEMO_ATTEMPTS: list[dict[str, Any]] = [
    # limit-taylor: bad, bad, warn, bad -> 21% 红灯急诊
    {"problem_id": "wzx-ch01-01", "node_id": "limit-taylor", "outcome": "bad", "stuck_stage": "思路转化卡壳", "one_line_reason": "加减项误用一阶等价替换，展开阶数未对齐分母 3 阶"},
    {"problem_id": "wzx-ch01-02", "node_id": "limit-taylor", "outcome": "bad", "stuck_stage": "思路转化卡壳", "one_line_reason": "tan x - sin x 直接替成 x - x 误得 0"},
    {"problem_id": "wzx-ch01-03", "node_id": "limit-taylor", "outcome": "warn", "stuck_stage": "审题/边界陷阱", "one_line_reason": "展开阶数对了，但分母 sin x - x 漏了负号"},
    {"problem_id": "wzx-ch01-04", "node_id": "limit-taylor", "outcome": "bad", "stuck_stage": "知识/结论盲区", "one_line_reason": "cos x 和 e^{-x^2/2} 忘记展开到 4 阶"},
    # equiv-trap: ok, warn, warn, ok, warn -> 73% 黄灯扫雷
    {"problem_id": "wzx-ch01-07", "node_id": "equiv-trap", "outcome": "warn", "stuck_stage": "审题/边界陷阱", "one_line_reason": "对 e^A - e^B 提公因子转化反应偏慢，轻微超时"},
    {"problem_id": "wzx-ch01-08", "node_id": "equiv-trap", "outcome": "ok"},
    {"problem_id": "wzx-ch01-09", "node_id": "equiv-trap", "outcome": "ok"},
    {"problem_id": "wzx-ch01-10", "node_id": "equiv-trap", "outcome": "warn", "stuck_stage": "审题/边界陷阱", "one_line_reason": "a^u - 1 忘记乘 ln 2"},
    # lopital-basic: 3 ok -> 100% 绿灯已打通
    {"problem_id": "wzx-ch02-01", "node_id": "lopital-basic", "outcome": "ok"},
    {"problem_id": "wzx-ch02-01", "node_id": "lopital-basic", "outcome": "ok"},
    {"problem_id": "wzx-ch02-02", "node_id": "lopital-basic", "outcome": "ok"},
    # mvt-aux: 1 bad -> 1/3 灰灯冷启动保护
    {"problem_id": "wzx-ch02-03", "node_id": "mvt-aux", "outcome": "bad", "stuck_stage": "思路转化卡壳", "one_line_reason": "没想起同乘积分因子 e^x 构造辅助函数"},
    # var-integral-limit: 只剩 1 道未做原题(wzx-ch03-02)，且近 3 题为 bad/warn/bad -> 25% 红灯急诊
    {"problem_id": "wzx-ch03-01", "node_id": "var-integral-limit", "outcome": "bad", "stuck_stage": "知识/结论盲区", "one_line_reason": "未把 x 提出积分号就直接求导，漏掉 ∫₀ˣ sin t dt 项"},
    {"problem_id": "wzx-ch03-01", "node_id": "var-integral-limit", "outcome": "warn", "stuck_stage": "思路转化卡壳", "one_line_reason": "拆项了但第一次洛必达消去中间项偏慢"},
    {"problem_id": "wzx-ch03-01", "node_id": "var-integral-limit", "outcome": "bad", "stuck_stage": "知识/结论盲区", "one_line_reason": "再次误直接将 t 换成 x 求导"},
]


def seed_fixed_nodes(db_path: Path | str | None = None) -> int:
    with get_conn(db_path) as conn:
        for node in FIXED_NODES:
            conn.execute(
                """
                INSERT INTO knowledge_nodes (
                  id, chapter_id, chapter_label, is_cross, name, note_ids_json, prereq_tags_json, sort_order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  chapter_id = excluded.chapter_id,
                  chapter_label = excluded.chapter_label,
                  is_cross = excluded.is_cross,
                  name = excluded.name,
                  note_ids_json = excluded.note_ids_json,
                  prereq_tags_json = excluded.prereq_tags_json,
                  sort_order = excluded.sort_order
                """,
                (
                    node["id"],
                    node["chapter_id"],
                    node["chapter_label"],
                    node["is_cross"],
                    node["name"],
                    json.dumps(node["note_ids"], ensure_ascii=False),
                    json.dumps(node["prereq_tags"], ensure_ascii=False),
                    node["sort_order"],
                ),
            )
    return len(FIXED_NODES)


def _jsonl_file_stamp(path: Path) -> tuple[int, int]:
    """返回 JSONL 文件的 (size, mtime_ns)，用于判断文件是否被改动过。"""
    st = path.stat()
    return int(st.st_size), int(st.st_mtime_ns)


def _record_imported_jsonl(
    filename: str,
    stamp: tuple[int, int],
    db_path: Path | str | None = None,
) -> None:
    from datetime import datetime, timezone

    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO imported_jsonl_files (filename, size, mtime_ns, imported_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(filename) DO UPDATE SET
              size = excluded.size,
              mtime_ns = excluded.mtime_ns,
              imported_at = excluded.imported_at
            """,
            (filename, stamp[0], stamp[1], datetime.now(timezone.utc).isoformat()),
        )


def _is_jsonl_already_imported(path: Path, db_path: Path | str | None) -> bool:
    """P0-5：文件指纹 (size, mtime_ns) 未变即视为已导入，冷重启不得复活被删题或覆盖用户编辑。"""
    try:
        stamp = _jsonl_file_stamp(path)
    except OSError:
        return False
    try:
        with get_conn(db_path) as conn:
            row = conn.execute(
                "SELECT size, mtime_ns FROM imported_jsonl_files WHERE filename = ?",
                (path.name,),
            ).fetchone()
    except Exception:
        return False
    if not row:
        return False
    return int(row["size"] or 0) == stamp[0] and int(row["mtime_ns"] or 0) == stamp[1]


def _insert_problem_if_absent(problem: dict[str, Any], *, conn: Any) -> None:
    """仅当题目不存在时才插入（保住用户删除与用户编辑）。"""
    conn.execute(
        """
        INSERT OR IGNORE INTO problems (
          id, source, node_id, prereq_tags_json, note_ids_json,
          stem_md, stem_image, official_solution_md,
          is_isomorphic, parent_problem_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            problem["id"],
            problem["source"],
            problem["node_id"],
            json.dumps(problem.get("prereq_tags", []), ensure_ascii=False),
            json.dumps(problem.get("note_ids", []), ensure_ascii=False),
            problem["stem_md"],
            problem.get("stem_image"),
            problem["official_solution_md"],
            1 if problem.get("is_isomorphic") else 0,
            problem.get("parent_problem_id"),
        ),
    )


def import_jsonl(
    jsonl_path: Path | str,
    db_path: Path | str | None = None,
    *,
    overwrite_existing: bool = True,
    mark_imported: bool = True,
) -> int:
    """
    导入 JSONL 题库。
    overwrite_existing=False（冷重启路径）使用 INSERT OR IGNORE：
    既不复活用户删除过的题目，也不覆盖用户编辑过的题目。
    """
    path = Path(jsonl_path)
    if not path.exists():
        raise FileNotFoundError(f"JSONL 文件不存在: {path}")
    # 先采集文件指纹再读取内容，防止导入期间文件被修改导致记录了新指纹却漏导新内容
    pre_stamp: tuple[int, int] | None = None
    if mark_imported:
        try:
            pre_stamp = _jsonl_file_stamp(path)
        except OSError:
            pre_stamp = None
    valid_nodes = {n["id"] for n in FIXED_NODES} | {n["id"] for n in list_nodes(db_path)}
    items_to_insert: list[dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        item = json.loads(line)
        node_id = (item.get("node_id") or "").strip()
        if not node_id:
            raise ValueError(f"{path.name}:{lineno} 缺少 node_id")
        if node_id not in valid_nodes:
            created = ensure_knowledge_node(
                node_id,
                (item.get("node_name") or node_id).strip(),
                chapter_id=item.get("chapter_id") or "ch-ext",
                chapter_label=item.get("chapter_label") or "专题拓展",
                note_ids=item.get("note_ids") or [],
                prereq_tags=item.get("prereq_tags") or [],
                db_path=db_path,
            )
            node_id = created["id"]
            item["node_id"] = node_id
            valid_nodes.add(node_id)
        items_to_insert.append(item)

    if items_to_insert:
        with get_conn(db_path) as conn:
            for item in items_to_insert:
                if overwrite_existing:
                    insert_problem(item, db_path=db_path, preserve_cache=True, conn=conn)
                else:
                    _insert_problem_if_absent(item, conn=conn)
    if mark_imported and pre_stamp is not None:
        _record_imported_jsonl(path.name, pre_stamp, db_path=db_path)
    return len(items_to_insert)


def init_database(
    db_path: Path | str | None = None,
    imports_dir: Path | str | None = None,
    seed_demo_attempts: bool = False,
) -> dict[str, Any]:
    ensure_schema(db_path)
    nodes_count = seed_fixed_nodes(db_path)

    # 仅在白名单为空时写入默认白名单，避免覆盖用户对话修改
    with get_conn(db_path) as conn:
        wl_cnt = conn.execute("SELECT COUNT(*) FROM learned_whitelist").fetchone()[0]
    if wl_cnt == 0:
        update_whitelist_tags(add_tags=DEFAULT_WHITELIST, db_path=db_path)

    imp_folder = Path(imports_dir) if imports_dir is not None else SETTINGS.imports_dir
    imported = 0
    skipped_files = 0
    if imp_folder.exists():
        for fp in sorted(imp_folder.glob("*.jsonl")):
            # P0-5：未改动的 JSONL 冷重启时跳过重导，避免复活被删题 / 覆盖用户编辑
            if _is_jsonl_already_imported(fp, db_path):
                skipped_files += 1
                continue
            imported += import_jsonl(fp, db_path=db_path, overwrite_existing=False)

    seeded_attempts = 0
    if seed_demo_attempts:
        with get_conn(db_path) as conn:
            att_cnt = conn.execute("SELECT COUNT(*) FROM attempt_logs").fetchone()[0]
        if att_cnt == 0:
            for item in DEMO_ATTEMPTS:
                record_attempt_log(
                    problem_id=item["problem_id"],
                    node_id=item["node_id"],
                    outcome=item["outcome"],
                    stuck_stage=item.get("stuck_stage"),
                    one_line_reason=item.get("one_line_reason"),
                    db_path=db_path,
                )
                seeded_attempts += 1

    return {
        "nodes_count": nodes_count,
        "problems_imported": imported,
        "seeded_attempts": seeded_attempts,
        "skipped_jsonl_files": skipped_files,
    }


def reset_attempts(db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute("DELETE FROM attempt_logs")


def main() -> None:
    parser = argparse.ArgumentParser(description="考研数学极简系统 SQLite 初始化与 JSONL 导入工具")
    parser.add_argument("--init-all", action="store_true", help="建表、写入固定题型树并导入 data/imports/*.jsonl")
    parser.add_argument("--jsonl", type=str, help="导入指定的 JSONL 题库文件")
    parser.add_argument("--seed-demo-attempts", action="store_true", help="若练习记录为空，写入少量体验数据")
    parser.add_argument("--reset-attempts", action="store_true", help="清空 attempt_logs 以便开始真实备考")
    args = parser.parse_args()

    if args.reset_attempts:
        reset_attempts()
        print("[OK] 已清空 attempt_logs")

    if args.init_all or args.seed_demo_attempts:
        res = init_database(seed_demo_attempts=args.seed_demo_attempts)
        print(f"[OK] 初始化完成: {res}")

    if args.jsonl:
        ensure_schema()
        seed_fixed_nodes()
        n = import_jsonl(args.jsonl)
        print(f"[OK] 已导入 {n} 道题: {args.jsonl}")

    if not any((args.init_all, args.jsonl, args.seed_demo_attempts, args.reset_attempts)):
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
