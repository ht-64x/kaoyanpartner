from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from backend.config import SETTINGS

VALID_OUTCOMES = ("ok", "warn", "bad", "careless")
VALID_STUCK_STAGES = ("知识/结论盲区", "思路转化卡壳", "审题/边界陷阱")
OUTCOME_SCORES = {"ok": 100, "warn": 55, "bad": 10}

# ============================================================
# P0-1：AI 生成标签 → 白名单规范标签的同义归一
# （仅做别名归一，未学的知识点依然会被严格拦截，绝不放松防超纲纪律）
# ============================================================
TAG_SYNONYMS: dict[str, str] = {
    "变限积分": "变限积分求导",
    "变上限积分": "变限积分求导",
    "变限积分求导公式": "变限积分求导",
    "积分上限函数": "变限积分求导",
    "定积分": "定积分计算",
    "定积分求值": "定积分计算",
    "定积分基本计算": "定积分计算",
    "定积分的计算": "定积分计算",
    "等价无穷小替换": "等价无穷小",
    "等价无穷小代换": "等价无穷小",
    "等价无穷小替换规则": "等价无穷小",
    "单调有界准则": "单调有界",
    "单调有界定理": "单调有界",
    "单调有界原理": "单调有界",
    "夹逼准则": "夹逼定理",
    "夹逼": "夹逼定理",
    "夹逼公式": "夹逼定理",
    "洛必达": "洛必达法则",
    "洛必达定律": "洛必达法则",
    "洛必达法则化简": "洛必达法则",
    "泰勒公式": "泰勒展开",
    "泰勒展开式": "泰勒展开",
    "泰勒级数": "泰勒展开",
    "分部积分法": "分部积分",
    "分部积分公式": "分部积分",
    "二重积分计算": "二重积分",
    "二重积分求值": "二重积分",
    "0/0 型极限": "0/0型极限",
    "0/0型": "0/0型极限",
    "零比零型极限": "0/0型极限",
    "1的无穷次方型极限": "1^∞型极限",
    "1^∞ 型极限": "1^∞型极限",
    "1^∞型": "1^∞型极限",
    "无穷小阶数判断": "无穷小阶数",
    "无穷小阶的比较": "无穷小阶数",
    "辅助函数构造": "辅助函数",
    "微分中值定理应用": "微分中值定理",
    "导数定义求导": "导数定义",
    "分段点导数": "分段函数",
}

# 归一结果若不在白名单内，且原始 tag 本身精确命中白名单，则保留原始 tag。
_WHITELIST_FUZZY_MIN_LEN = 4


def _canonicalize_tag(tag: str) -> str:
    """把 AI 生成的白名单标签变体归一为规范标签（无别名则原样返回）。"""
    raw = (tag or "").strip()
    if not raw:
        return raw
    if raw in TAG_SYNONYMS:
        return TAG_SYNONYMS[raw]
    compact = raw.replace(" ", "")
    if compact in TAG_SYNONYMS:
        return TAG_SYNONYMS[compact]
    lowered = compact.lower()
    if lowered in TAG_SYNONYMS:
        return TAG_SYNONYMS[lowered]
    return raw


def _is_tag_learned(tag: str, whitelist: set[str], whitelist_canonical: set[str]) -> bool:
    """判断某前置标签是否属于已学范围（语义等价即可，不做模糊猜想）。"""
    raw = (tag or "").strip()
    if not raw:
        return True
    if raw in whitelist:
        return True
    canonical = _canonicalize_tag(raw)
    if canonical == raw:
        return raw in whitelist_canonical
    if canonical in whitelist or canonical in whitelist_canonical:
        return True
    # 归一结果无人学过（用户只学了原始写法）时，保留原始精确命中
    if raw in whitelist_canonical:
        return True
    # 仅允许安全后缀变体（如 "变限积分求导公式" 对应 "变限积分求导"），绝不做任意 endswith 防止 "反常定积分计算" 绕过白名单
    _SAFE_TAG_SUFFIXES = ("法", "公式", "定理", "准则", "规则", "技巧", "应用", "性质", "替换", "代换", "化简")
    for known in whitelist_canonical:
        if len(known) >= _WHITELIST_FUZZY_MIN_LEN and raw.startswith(known):
            suffix = raw[len(known):].strip()
            if suffix in _SAFE_TAG_SUFFIXES:
                return True
    return False


def _missing_tags(prereq_tags: list[str], whitelist: set[str]) -> set[str]:
    """返回未被白名单覆盖的前置标签集合（已经过同义归一）。"""
    if not prereq_tags:
        return set()
    whitelist_canonical = {_canonicalize_tag(t) for t in whitelist}
    missing: set[str] = set()
    for tag in prereq_tags:
        if not _is_tag_learned(tag, whitelist, whitelist_canonical):
            missing.add(tag)
    return missing


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS imported_jsonl_files (
  filename TEXT PRIMARY KEY,
  size INTEGER,
  mtime_ns INTEGER,
  imported_at TEXT
);

CREATE TABLE IF NOT EXISTS knowledge_nodes (
  id TEXT PRIMARY KEY,
  chapter_id TEXT NOT NULL,
  chapter_label TEXT NOT NULL,
  is_cross INTEGER DEFAULT 0,
  name TEXT NOT NULL,
  note_ids_json TEXT NOT NULL,
  prereq_tags_json TEXT NOT NULL DEFAULT '[]',
  sort_order INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS problems (
  id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  node_id TEXT NOT NULL,
  prereq_tags_json TEXT NOT NULL,
  note_ids_json TEXT NOT NULL,
  stem_md TEXT NOT NULL,
  stem_image TEXT,
  official_solution_md TEXT NOT NULL,
  hint_json TEXT,
  skeleton_json TEXT,
  is_isomorphic INTEGER DEFAULT 0,
  parent_problem_id TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (node_id) REFERENCES knowledge_nodes(id)
);

CREATE TABLE IF NOT EXISTS learned_whitelist (
  tag TEXT PRIMARY KEY,
  learned_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS attempt_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  problem_id TEXT NOT NULL,
  node_id TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'warn', 'bad', 'careless')),
  stuck_stage TEXT,
  one_line_reason TEXT,
  elapsed_seconds INTEGER,
  is_overtime INTEGER DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (problem_id) REFERENCES problems(id),
  FOREIGN KEY (node_id) REFERENCES knowledge_nodes(id)
);

CREATE TABLE IF NOT EXISTS chat_turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  problem_id TEXT,
  step_id TEXT,
  role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
  content TEXT NOT NULL,
  image_path TEXT,
  stuck_round INTEGER DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_sessions (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  active_problem_id TEXT,
  updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
  content TEXT NOT NULL,
  image_url TEXT,
  meta_tag TEXT DEFAULT '',
  is_escape INTEGER DEFAULT 0,
  payload_json TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_problems_node ON problems(node_id);
CREATE INDEX IF NOT EXISTS idx_attempts_node_time ON attempt_logs(node_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_attempts_problem ON attempt_logs(problem_id);
CREATE INDEX IF NOT EXISTS idx_chat_isolation ON chat_turns(session_id, problem_id, step_id, id);
CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id, id);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated ON chat_sessions(updated_at DESC);
"""


def _resolve_db_path(db_path: Path | str | None = None) -> Path:
    return Path(db_path) if db_path is not None else SETTINGS.db_path


@contextmanager
def get_conn(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    path = _resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 短事务，避免云盘同步目录出现 WAL/SHM 锁冲突。
    # P1-1：journal_mode 是持久化到数据库文件的设置，只应在 ensure_schema() 里设置一次，
    # 每条 SQL 都执行 PRAGMA journal_mode = DELETE 会额外加锁并显著拖慢批量写入。
    conn = sqlite3.connect(str(path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_schema(db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        # journal_mode 必须放在事务之外单独切换（SQLite 不允许在活动事务里改 journal_mode）
        try:
            conn.execute("PRAGMA journal_mode = DELETE;")
        except sqlite3.OperationalError:
            pass
        conn.executescript(SCHEMA_SQL)
        # 兼容旧表缺少扩展列
        node_cols = {r["name"] for r in conn.execute("PRAGMA table_info(knowledge_nodes)").fetchall()}
        if "prereq_tags_json" not in node_cols:
            conn.execute("ALTER TABLE knowledge_nodes ADD COLUMN prereq_tags_json TEXT NOT NULL DEFAULT '[]'")
        prob_cols = {r["name"] for r in conn.execute("PRAGMA table_info(problems)").fetchall()}
        if "hint_json" not in prob_cols:
            conn.execute("ALTER TABLE problems ADD COLUMN hint_json TEXT")
        if "skeleton_json" not in prob_cols:
            conn.execute("ALTER TABLE problems ADD COLUMN skeleton_json TEXT")


def backup_database(
    db_path: Path | str | None = None,
    backup_dir: Path | str | None = None,
    force: bool = False,
) -> Path | None:
    """使用 sqlite3 backup API 生成每日自动快照（force 时绝不覆盖同日更早的快照）。"""
    src = _resolve_db_path(db_path)
    if not src.exists():
        return None
    target_dir = Path(backup_dir) if backup_dir is not None else SETTINGS.backups_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    day_str = now.strftime("%Y%m%d")
    dest = target_dir / f"kaoyan_{day_str}.db"
    if dest.exists() and not force:
        return dest
    if dest.exists():
        # P1-1：同一天第二次强制备份写入带时间戳/序号的新文件，保留上一份快照
        stamp = now.strftime("%H%M%S")
        dest = target_dir / f"kaoyan_{day_str}_{stamp}.db"
        counter = 2
        while dest.exists():
            dest = target_dir / f"kaoyan_{day_str}_{stamp}_{counter}.db"
            counter += 1

    # 使用 closing 确保 Windows 上 SQLite 文件句柄立即释放，避免备份文件被占用
    with closing(sqlite3.connect(str(src), timeout=15.0)) as src_conn:
        with closing(sqlite3.connect(str(dest), timeout=15.0)) as dst_conn:
            src_conn.backup(dst_conn)
    return dest


def _effective_outcome(attempt: dict[str, Any]) -> str | None:
    outcome = attempt.get("outcome")
    if outcome == "careless":
        return None
    if outcome == "ok" and int(attempt.get("is_overtime") or 0) == 1:
        return "warn"
    if outcome in OUTCOME_SCORES:
        return outcome
    return None


def evaluate_node_health(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    """
    纯函数：滑动窗口健康度诊断（近 5 次有效记录，剔除 careless，冷启动 <3 保护）。
    attempts 按时间从旧到新排列。
    """
    effective_items: list[dict[str, Any]] = []
    careless_count = 0
    for item in attempts:
        eff = _effective_outcome(item)
        if eff is None:
            if item.get("outcome") == "careless":
                careless_count += 1
            continue
        effective_items.append({**item, "effective_outcome": eff})

    recent_items = effective_items[-5:]
    recent_outcomes = [x["effective_outcome"] for x in recent_items]
    ok_count = recent_outcomes.count("ok")
    warn_count = recent_outcomes.count("warn")
    bad_count = recent_outcomes.count("bad")

    # 高频卡壳环节与最新有效一句话死因（优先取最近非 ok 记录）
    stage_counter: Counter[str] = Counter()
    latest_reason = ""
    for item in reversed(recent_items):
        if item["effective_outcome"] in ("bad", "warn"):
            stage = (item.get("stuck_stage") or "").strip()
            if stage:
                stage_counter[stage] += 1
            reason = (item.get("one_line_reason") or "").strip()
            if reason and not latest_reason:
                latest_reason = reason

    top_stuck_stage = stage_counter.most_common(1)[0][0] if stage_counter else ("无高频卡点" if ok_count == len(recent_items) and len(recent_items) >= 3 else "待采集")

    n = len(recent_items)
    if n < 3:
        return {
            "bucket": "cold",
            "status_text": "未满3题",
            "score": None,
            "bar_pct": round((n / 3) * 100),
            "display_pct": f"{n}/3",
            "summary": f"已记录 {n} 题，满 3 题后正式亮灯（不参与急诊红榜排序）",
            "recent": recent_outcomes,
            "recent_details": [
                {
                    "outcome": x["effective_outcome"],
                    "problem_id": x.get("problem_id"),
                    "stuck_stage": x.get("stuck_stage"),
                    "one_line_reason": x.get("one_line_reason"),
                    "created_at": x.get("created_at"),
                }
                for x in recent_items
            ],
            "ok_count": ok_count,
            "warn_count": warn_count,
            "bad_count": bad_count,
            "careless_ignored": careless_count,
            "stuck_stage": top_stuck_stage if stage_counter else "样本不足",
            "death_cause": latest_reason or f"样本不足（{n}/3），满 3 题后再正式亮灯",
        }

    score = round(sum(OUTCOME_SCORES[o] for o in recent_outcomes) / n)
    if score < 45:
        bucket = "red"
        status_text = "急诊"
        summary = "薄弱高频卡壳，建议立刻针对出题爆破"
    elif score < 78:
        bucket = "amber"
        status_text = "扫雷"
        summary = "基本会做但偶发超时或踩边界陷阱，提示提速/扫雷"
    else:
        bucket = "green"
        status_text = "已打通"
        summary = "近期限时独立稳定做对，已沉底退出高频出题池"

    death_cause = latest_reason
    if not death_cause:
        if bucket == "green":
            death_cause = f"近 {n} 次限时独立对 {ok_count} 次，已稳步打通"
        elif bucket == "amber":
            death_cause = "偶发超时或边界疏忽，建议限时巩固"
        else:
            death_cause = "近期连续卡壳，建议生成板书拆解核心步骤"

    return {
        "bucket": bucket,
        "status_text": status_text,
        "score": score,
        "bar_pct": score,
        "display_pct": f"{score}%",
        "summary": summary,
        "recent": recent_outcomes,
        "recent_details": [
            {
                "outcome": x["effective_outcome"],
                "problem_id": x.get("problem_id"),
                "stuck_stage": x.get("stuck_stage"),
                "one_line_reason": x.get("one_line_reason"),
                "created_at": x.get("created_at"),
            }
            for x in recent_items
        ],
        "ok_count": ok_count,
        "warn_count": warn_count,
        "bad_count": bad_count,
        "careless_ignored": careless_count,
        "stuck_stage": top_stuck_stage,
        "death_cause": death_cause,
    }


def _row_to_problem(row: sqlite3.Row, include_official: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": row["id"],
        "source": row["source"],
        "node_id": row["node_id"],
        "prereq_tags": json.loads(row["prereq_tags_json"] or "[]"),
        "note_ids": json.loads(row["note_ids_json"] or "[]"),
        "stem_md": row["stem_md"],
        "stem_image": row["stem_image"],
        "is_isomorphic": bool(row["is_isomorphic"]),
        "parent_problem_id": row["parent_problem_id"],
        "has_skeleton": bool(row["skeleton_json"]),
        "created_at": row["created_at"],
    }
    if include_official:
        data["official_solution_md"] = row["official_solution_md"]
        data["skeleton_json"] = row["skeleton_json"]
        data["hint_json"] = row["hint_json"]
    return data


def _row_to_node(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "chapter_id": row["chapter_id"],
        "chapter_label": row["chapter_label"],
        "is_cross": bool(row["is_cross"]),
        "name": row["name"],
        "note_ids": json.loads(row["note_ids_json"] or "[]"),
        "prereq_tags": json.loads(row["prereq_tags_json"] or "[]"),
        "sort_order": row["sort_order"],
    }


def get_whitelist(db_path: Path | str | None = None) -> list[str]:
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT tag FROM learned_whitelist ORDER BY tag").fetchall()
    return [r["tag"] for r in rows]


def update_whitelist_tags(
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    added: list[str] = []
    removed: list[str] = []
    now = datetime.now(timezone.utc).isoformat()
    with get_conn(db_path) as conn:
        existing = {r["tag"] for r in conn.execute("SELECT tag FROM learned_whitelist").fetchall()}
        for raw in add_tags or []:
            tag = raw.strip()
            if tag and tag not in existing:
                conn.execute(
                    "INSERT OR IGNORE INTO learned_whitelist (tag, learned_at) VALUES (?, ?)",
                    (tag, now),
                )
                existing.add(tag)
                added.append(tag)
        for raw in remove_tags or []:
            tag = raw.strip()
            if tag and tag in existing:
                conn.execute("DELETE FROM learned_whitelist WHERE tag = ?", (tag,))
                existing.remove(tag)
                removed.append(tag)
    return {"added": added, "removed": removed, "whitelist": sorted(existing)}


def list_nodes(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT * FROM knowledge_nodes ORDER BY sort_order, id").fetchall()
    return [_row_to_node(r) for r in rows]


def get_node(node_id: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM knowledge_nodes WHERE id = ?", (node_id,)).fetchone()
    return _row_to_node(row) if row else None


def get_problem(
    problem_id: str,
    include_official: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    return _row_to_problem(row, include_official=include_official) if row else None


def save_problem_skeleton(problem_id: str, skeleton: dict[str, Any], db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE problems SET skeleton_json = ? WHERE id = ?",
            (json.dumps(skeleton, ensure_ascii=False), problem_id),
        )


def save_problem_hint(problem_id: str, hint: dict[str, Any], db_path: Path | str | None = None) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE problems SET hint_json = ? WHERE id = ?",
            (json.dumps(hint, ensure_ascii=False), problem_id),
        )


def insert_problem(
    problem: dict[str, Any],
    db_path: Path | str | None = None,
    preserve_cache: bool = True,
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    def _exec(active_conn: sqlite3.Connection) -> None:
        if preserve_cache:
            active_conn.execute(
                """
                INSERT INTO problems (
                  id, source, node_id, prereq_tags_json, note_ids_json,
                  stem_md, stem_image, official_solution_md,
                  is_isomorphic, parent_problem_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  source = excluded.source,
                  node_id = excluded.node_id,
                  prereq_tags_json = excluded.prereq_tags_json,
                  note_ids_json = excluded.note_ids_json,
                  stem_md = excluded.stem_md,
                  stem_image = excluded.stem_image,
                  official_solution_md = excluded.official_solution_md,
                  is_isomorphic = excluded.is_isomorphic,
                  parent_problem_id = excluded.parent_problem_id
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
        else:
            active_conn.execute(
                """
                INSERT OR REPLACE INTO problems (
                  id, source, node_id, prereq_tags_json, note_ids_json,
                  stem_md, stem_image, official_solution_md,
                  hint_json, skeleton_json, is_isomorphic, parent_problem_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    problem.get("hint_json"),
                    problem.get("skeleton_json"),
                    1 if problem.get("is_isomorphic") else 0,
                    problem.get("parent_problem_id"),
                ),
            )

    if conn is not None:
        _exec(conn)
        return
    with get_conn(db_path) as active_conn:
        _exec(active_conn)


def get_node_attempts(node_id: str, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM attempt_logs WHERE node_id = ? ORDER BY id ASC",
            (node_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_effective_attempted_problem_ids(db_path: Path | str | None = None) -> set[str]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT problem_id FROM attempt_logs WHERE outcome != 'careless'"
        ).fetchall()
    return {r["problem_id"] for r in rows}


def record_attempt_log(
    problem_id: str,
    node_id: str,
    outcome: str,
    stuck_stage: str | None = None,
    one_line_reason: str | None = None,
    elapsed_seconds: int | None = None,
    is_overtime: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"非法 outcome: {outcome}，仅允许 {VALID_OUTCOMES}")
    clean_stage = (stuck_stage or "").strip() or None
    if clean_stage and clean_stage not in VALID_STUCK_STAGES:
        clean_stage = None
    clean_reason = (one_line_reason or "").strip()[:120] or None

    with get_conn(db_path) as conn:
        prob = conn.execute("SELECT id, node_id FROM problems WHERE id = ?", (problem_id,)).fetchone()
        if not prob:
            raise ValueError(f"未找到题目: {problem_id}")
        target_node = node_id if conn.execute("SELECT 1 FROM knowledge_nodes WHERE id = ?", (node_id,)).fetchone() else prob["node_id"]
        cur = conn.execute(
            """
            INSERT INTO attempt_logs (
              problem_id, node_id, outcome, stuck_stage, one_line_reason, elapsed_seconds, is_overtime
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                problem_id,
                target_node,
                outcome,
                clean_stage if outcome != "careless" else None,
                clean_reason if outcome != "careless" else None,
                elapsed_seconds,
                1 if is_overtime else 0,
            ),
        )
        attempt_id = cur.lastrowid

    health = evaluate_node_health(get_node_attempts(target_node, db_path))
    return {
        "attempt_id": attempt_id,
        "problem_id": problem_id,
        "node_id": target_node,
        "outcome": outcome,
        "intercepted_careless": outcome == "careless",
        "health": health,
    }


def ensure_knowledge_node(
    node_id: str,
    name: str,
    *,
    chapter_id: str = "ch-ext",
    chapter_label: str = "专题拓展",
    is_cross: bool = False,
    note_ids: list[str] | None = None,
    prereq_tags: list[str] | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """按需动态创建新知识点节点（若已存在则直接返回，支持错点地图随讲题自然生长）。"""
    import re

    clean_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", (node_id or "").strip().lower()).strip("-")
    if not clean_id:
        clean_id = "node-" + re.sub(r"[^a-zA-Z0-9\u4e00-\u9fa5]+", "-", (name or "custom").strip()).strip("-")[:24]
    clean_name = (name or clean_id).strip()[:60]
    clean_ch_id = (chapter_id or "ch-ext").strip()[:24]
    clean_ch_label = (chapter_label or "专题拓展").strip()[:24]

    with get_conn(db_path) as conn:
        existing = conn.execute("SELECT * FROM knowledge_nodes WHERE id = ?", (clean_id,)).fetchone()
        if existing:
            return _row_to_node(existing)
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 100) FROM knowledge_nodes").fetchone()[0]
        conn.execute(
            """
            INSERT INTO knowledge_nodes (
              id, chapter_id, chapter_label, is_cross, name, note_ids_json, prereq_tags_json, sort_order
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_id,
                clean_ch_id,
                clean_ch_label,
                1 if is_cross else 0,
                clean_name,
                json.dumps(note_ids or [], ensure_ascii=False),
                json.dumps(prereq_tags or [], ensure_ascii=False),
                int(max_order) + 10,
            ),
        )
        row = conn.execute("SELECT * FROM knowledge_nodes WHERE id = ?", (clean_id,)).fetchone()
    return _row_to_node(row)


def get_map_snapshot(db_path: Path | str | None = None, include_empty: bool = False) -> dict[str, Any]:
    nodes = list_nodes(db_path)
    whitelist = set(get_whitelist(db_path))
    attempted_ids = get_effective_attempted_problem_ids(db_path)

    with get_conn(db_path) as conn:
        prob_rows = conn.execute("SELECT * FROM problems ORDER BY is_isomorphic ASC, id ASC").fetchall()
        att_rows = conn.execute("SELECT * FROM attempt_logs ORDER BY id ASC").fetchall()

    probs_by_node: dict[str, list[dict[str, Any]]] = {}
    for row in prob_rows:
        p = _row_to_problem(row, include_official=False)
        probs_by_node.setdefault(p["node_id"], []).append(p)

    atts_by_node: dict[str, list[dict[str, Any]]] = {}
    for row in att_rows:
        atts_by_node.setdefault(row["node_id"], []).append(dict(row))

    counts = {"red": 0, "amber": 0, "green": 0, "cold": 0}
    enriched_nodes: list[dict[str, Any]] = []
    for node in nodes:
        nid = node["id"]
        node_atts = atts_by_node.get(nid, [])
        health = evaluate_node_health(node_atts)
        # 默认仅显示真正产生过有效练习/错点记录的节点，清空错点地图后就是真正空白且随讲题自然生长
        if not include_empty and len(health["recent"]) == 0:
            continue
        counts[health["bucket"]] += 1

        node_probs = probs_by_node.get(nid, [])
        eligible_orig_unseen = [
            p for p in node_probs
            if (not p["is_isomorphic"])
            and not _missing_tags(p["prereq_tags"], whitelist)
            and p["id"] not in attempted_ids
        ]
        blocked_tags: set[str] = set()
        for p in node_probs:
            if not p["is_isomorphic"]:
                blocked_tags.update(_missing_tags(p["prereq_tags"], whitelist))

        iso_count = sum(1 for p in node_probs if p["is_isomorphic"])
        template_id = next((p["id"] for p in node_probs if not p["is_isomorphic"]), None)

        enriched_nodes.append(
            {
                **node,
                "health": health,
                "total_problem_count": len(node_probs),
                "unseen_eligible_count": len(eligible_orig_unseen),
                "iso_count": iso_count,
                "needs_isomorphic": len(eligible_orig_unseen) <= 1 and template_id is not None,
                "blocked_by_tags": sorted(blocked_tags),
            }
        )

    return {
        "counts": counts,
        "red_count": counts["red"],
        "nodes": enriched_nodes,
        "whitelist_count": len(whitelist),
    }


def query_eligible_problems(
    *,
    topic: str | None = None,
    node_id: str | None = None,
    count: int = 2,
    weak_focus: bool = False,
    ignore_whitelist: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """
    严格按已学白名单过滤抽题：仅当全部前置标签均在 learned_whitelist 内（含同义归一）才返回。
    ignore_whitelist=True 仅在用户明确要求“跨全部已导入书目搜索”时由 Agent 传入。

    返回：{problems, all_eligible_count, unseen_eligible_by_node,
           blocked_missing_tags, blocked_count, candidate_template_id}
    """
    whitelist = set(get_whitelist(db_path))
    attempted_ids = get_effective_attempted_problem_ids(db_path)
    nodes_map = {n["id"]: n for n in list_nodes(db_path)}

    with get_conn(db_path) as conn:
        prob_rows = conn.execute("SELECT * FROM problems ORDER BY is_isomorphic ASC, id ASC").fetchall()
        att_rows = conn.execute("SELECT * FROM attempt_logs ORDER BY id ASC").fetchall()

    atts_by_node: dict[str, list[dict[str, Any]]] = {}
    for r in att_rows:
        atts_by_node.setdefault(r["node_id"], []).append(dict(r))

    node_health = {nid: evaluate_node_health(atts_by_node.get(nid, [])) for nid in nodes_map}

    all_probs = [_row_to_problem(r, include_official=False) for r in prob_rows]

    def _haystack(p: dict[str, Any]) -> str:
        node = nodes_map.get(p["node_id"], {})
        return " ".join(
            [
                p.get("stem_md") or "",
                p.get("source") or "",
                " ".join(p.get("prereq_tags") or []),
                node.get("name", "") or "",
                node.get("chapter_label", "") or "",
            ]
        ).lower()

    # 检索命中数（多词命中越多越靠前），未走 topic 检索时全部为 0
    hit_counts: dict[str, int] = {}
    target_probs: list[dict[str, Any]] = []
    if node_id:
        target_probs = [p for p in all_probs if p["node_id"] == node_id]
    elif topic:
        kw = topic.strip().lower()
        for p in all_probs:
            if kw in _haystack(p):
                target_probs.append(p)
        if not target_probs:
            # 多词回退匹配：source / chapter_label 也纳入检索范围
            tokens = [t for t in re.split(r"[\s,，、/|·]+", kw.replace("型", " ").replace("的", " ")) if len(t) >= 2]
            if tokens:
                all_hits: list[tuple[dict[str, Any], int]] = []
                any_hits: list[tuple[dict[str, Any], int]] = []
                for p in all_probs:
                    hay = _haystack(p)
                    hits = sum(1 for t in tokens if t in hay)
                    if hits == 0:
                        continue
                    any_hits.append((p, hits))
                    if hits == len(tokens):
                        all_hits.append((p, hits))
                # 优先“全部词命中”，零命中时才退回“任意词命中”
                chosen = all_hits if all_hits else any_hits
                chosen.sort(key=lambda item: (-item[1], item[0]["id"]))
                for p, hits in chosen:
                    hit_counts[p["id"]] = hits
                    target_probs.append(p)
    else:
        target_probs = all_probs

    eligible: list[dict[str, Any]] = []
    blocked_missing: set[str] = set()
    blocked_count = 0
    for p in target_probs:
        missing = _missing_tags(p["prereq_tags"], whitelist)
        if not missing or ignore_whitelist:
            eligible.append(p)
        else:
            blocked_count += 1
            blocked_missing.update(missing)

    bucket_rank = {"red": 0, "amber": 1, "cold": 2, "green": 3}

    def sort_key(p: dict[str, Any]) -> tuple[Any, ...]:
        unseen_rank = 0 if p["id"] not in attempted_ids else 1
        orig_rank = 0 if not p["is_isomorphic"] else 1
        h = node_health.get(p["node_id"], {"bucket": "cold", "score": 50})
        # 检索场景下先按 token 命中数降序（未检索时一律 0，等价于原有排序）
        token_rank = -hit_counts.get(p["id"], 0)
        if weak_focus:
            score_val = h["score"] if h["score"] is not None else 50
            return (token_rank, bucket_rank.get(h["bucket"], 2), score_val, unseen_rank, orig_rank, p["id"])
        return (token_rank, unseen_rank, orig_rank, bucket_rank.get(h["bucket"], 2), p["id"])

    eligible.sort(key=sort_key)

    unseen_orig_by_node: dict[str, int] = {}
    for p in eligible:
        if (not p["is_isomorphic"]) and p["id"] not in attempted_ids:
            unseen_orig_by_node[p["node_id"]] = unseen_orig_by_node.get(p["node_id"], 0) + 1

    # 如果定向单一节点，补充精确的未做原题余量
    if node_id:
        unseen_orig_by_node.setdefault(node_id, 0)

    template_id = next((p["id"] for p in eligible if not p["is_isomorphic"]), None)

    return {
        "problems": eligible[: max(1, count)],
        "all_eligible_count": len(eligible),
        "unseen_eligible_by_node": unseen_orig_by_node,
        "blocked_missing_tags": sorted(blocked_missing),
        "blocked_count": blocked_count,
        "candidate_template_id": template_id,
    }


def add_chat_turn(
    session_id: str,
    role: str,
    content: str,
    *,
    problem_id: str | None = None,
    step_id: str | None = None,
    image_path: str | None = None,
    stuck_round: int = 0,
    db_path: Path | str | None = None,
) -> int:
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO chat_turns (
              session_id, problem_id, step_id, role, content, image_path, stuck_round
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, problem_id, step_id, role, content, image_path, stuck_round),
        )
        return int(cur.lastrowid)


def get_step_turns(
    session_id: str,
    problem_id: str,
    step_id: str,
    limit: int = 8,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM chat_turns
            WHERE session_id = ? AND problem_id = ? AND step_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (session_id, problem_id, step_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_step_stuck_round(
    session_id: str,
    problem_id: str,
    step_id: str,
    db_path: Path | str | None = None,
) -> int:
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT MAX(stuck_round) AS max_round FROM chat_turns
            WHERE session_id = ? AND problem_id = ? AND step_id = ?
            """,
            (session_id, problem_id, step_id),
        ).fetchone()
    return int(row["max_round"] or 0) if row else 0


def get_problem_turns(
    session_id: str,
    problem_id: str,
    limit: int = 12,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM chat_turns
            WHERE session_id = ? AND problem_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (session_id, problem_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_global_turns(
    session_id: str,
    limit: int = 6,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM chat_turns
            WHERE session_id = ? AND problem_id IS NULL AND step_id IS NULL
            ORDER BY id DESC LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_recent_session_turns(
    session_id: str,
    limit: int = 8,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """读取本会话最近若干轮上下文（含题图/板书记录），供全局 ReAct Agent 保持连贯记忆。"""
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM chat_turns
            WHERE session_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_user_memory_summary(node_id: str, db_path: Path | str | None = None) -> str:
    """生成 100-200 字结构化长期记忆，注入 <user_memory>。"""
    node = get_node(node_id, db_path)
    attempts = get_node_attempts(node_id, db_path)
    health = evaluate_node_health(attempts)
    name = node["name"] if node else node_id
    if health["bucket"] == "cold":
        return (
            f"题型节点：{name}。当前处于冷启动保护态（已有效采样 {len(health['recent'])}/3 题）。"
            f"最近卡点：{health['death_cause']}。"
        )
    return (
        f"题型节点：{name}。近 {len(health['recent'])} 题健康度 {health['display_pct']}（{health['status_text']}）："
        f"{health['ok_count']}次独立对、{health['warn_count']}次超时/提示、{health['bad_count']}次卡壳。"
        f"高频卡壳环节：{health['stuck_stage']}。高频死因：{health['death_cause']}。"
        f"讲题时请重点盯防该卡点，简短精准。"
    )


# ============================================================
# 完整对话记录持久化（用于刷新页面不丢失 & 左侧历史会话列表）
# ============================================================


def _make_session_title(text: str) -> str:
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return "新对话"
    return cleaned[:22] + ("…" if len(cleaned) > 22 else "")


def upsert_chat_session(
    session_id: str,
    title_hint: str = "",
    active_problem_id: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    title = _make_session_title(title_hint)
    with get_conn(db_path) as conn:
        existing = conn.execute(
            "SELECT id, title, active_problem_id FROM chat_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE chat_sessions SET updated_at = ?, active_problem_id = ? WHERE id = ?",
                (
                    now,
                    active_problem_id if active_problem_id is not None else existing["active_problem_id"],
                    session_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO chat_sessions (id, title, active_problem_id, updated_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, title, active_problem_id, now, now),
            )


def append_chat_message(
    session_id: str,
    role: str,
    content: str,
    *,
    image_url: str | None = None,
    meta_tag: str = "",
    is_escape: bool = False,
    payload: dict[str, Any] | None = None,
    db_path: Path | str | None = None,
) -> int:
    now = datetime.now(timezone.utc).isoformat()
    payload_str = json.dumps(payload, ensure_ascii=False) if payload else None
    with get_conn(db_path) as conn:
        if not conn.execute("SELECT 1 FROM chat_sessions WHERE id = ?", (session_id,)).fetchone():
            conn.execute(
                """
                INSERT INTO chat_sessions (id, title, updated_at, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (session_id, _make_session_title(content), now, now),
            )
        cur = conn.execute(
            """
            INSERT INTO chat_messages (
              session_id, role, content, image_url, meta_tag, is_escape, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, role, content, image_url, meta_tag or "", 1 if is_escape else 0, payload_str, now),
        )
        conn.execute("UPDATE chat_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
        return int(cur.lastrowid)


def list_chat_sessions(limit: int = 40, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.title, s.active_problem_id, s.updated_at, s.created_at,
                   COUNT(m.id) AS message_count
            FROM chat_sessions s
            LEFT JOIN chat_messages m ON m.session_id = s.id
            GROUP BY s.id
            ORDER BY s.updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_chat_session_messages(session_id: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    with get_conn(db_path) as conn:
        session_row = conn.execute(
            "SELECT id, title, active_problem_id, updated_at, created_at FROM chat_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if not session_row:
            return None
        msg_rows = conn.execute(
            "SELECT * FROM chat_messages WHERE session_id = ? ORDER BY id ASC",
            (session_id,),
        ).fetchall()

    messages: list[dict[str, Any]] = []
    for r in msg_rows:
        payload: dict[str, Any] = {}
        if r["payload_json"]:
            try:
                payload = json.loads(r["payload_json"])
            except Exception:
                payload = {}
        messages.append(
            {
                "id": r["id"],
                "role": r["role"],
                "content": r["content"],
                "image_url": r["image_url"],
                "meta_tag": r["meta_tag"] or "",
                "is_escape": bool(r["is_escape"]),
                "problems": payload.get("problems", []),
                "pdf_exports": payload.get("pdf_exports", []),
                "board_problem": payload.get("board_problem"),
                "created_at": r["created_at"],
            }
        )
    session_dict = dict(session_row)
    active_problem: dict[str, Any] | None = None
    if session_dict.get("active_problem_id"):
        prob = get_problem(session_dict["active_problem_id"], include_official=False, db_path=db_path)
        if prob:
            active_problem = {
                "id": prob["id"],
                "source": prob["source"],
                "node_id": prob["node_id"],
                "stem_md": prob["stem_md"],
                "is_isomorphic": bool(prob.get("is_isomorphic")),
            }
    session_dict["active_problem"] = active_problem
    return {
        "session": session_dict,
        "messages": messages,
    }


def delete_chat_session(session_id: str, db_path: Path | str | None = None) -> bool:
    with get_conn(db_path) as conn:
        conn.execute("DELETE FROM chat_turns WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
        cur = conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))
        return cur.rowcount > 0


def rename_chat_session(session_id: str, new_title: str, db_path: Path | str | None = None) -> bool:
    clean = _make_session_title(new_title)
    now = datetime.now(timezone.utc).isoformat()
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "UPDATE chat_sessions SET title = ?, updated_at = ? WHERE id = ?",
            (clean, now, session_id),
        )
        return cur.rowcount > 0


def delete_other_chat_sessions(keep_session_id: str, db_path: Path | str | None = None) -> int:
    with get_conn(db_path) as conn:
        conn.execute("DELETE FROM chat_turns WHERE session_id != ?", (keep_session_id,))
        conn.execute("DELETE FROM chat_messages WHERE session_id != ?", (keep_session_id,))
        cur = conn.execute("DELETE FROM chat_sessions WHERE id != ?", (keep_session_id,))
        return int(cur.rowcount)


def delete_attempts(
    *,
    scope: str = "all",
    node_id: str | None = None,
    problem_id: str | None = None,
    attempt_id: int | None = None,
    outcome: str | None = None,
    last_n: int | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """清理/删除做题与错题记录（全清前自动创建快照备份）。"""
    norm_scope = (scope or "all").strip().lower()
    backup_path: str | None = None
    if norm_scope == "all" and not outcome:
        dest = backup_database(db_path=db_path, force=True)
        backup_path = str(dest) if dest else None

    clean_outcome = outcome.strip().lower() if outcome else None
    if clean_outcome and clean_outcome not in VALID_OUTCOMES:
        raise ValueError(f"非法 outcome 过滤值: {outcome}")

    with get_conn(db_path) as conn:
        if norm_scope == "all":
            if clean_outcome:
                cur = conn.execute("DELETE FROM attempt_logs WHERE outcome = ?", (clean_outcome,))
            else:
                cur = conn.execute("DELETE FROM attempt_logs")
            deleted = int(cur.rowcount)
        elif norm_scope == "node":
            if not node_id:
                raise ValueError("scope=node 需要提供 node_id")
            if clean_outcome:
                cur = conn.execute(
                    "DELETE FROM attempt_logs WHERE node_id = ? AND outcome = ?",
                    (node_id, clean_outcome),
                )
            else:
                cur = conn.execute("DELETE FROM attempt_logs WHERE node_id = ?", (node_id,))
            deleted = int(cur.rowcount)
        elif norm_scope == "problem":
            if not problem_id:
                raise ValueError("scope=problem 需要提供 problem_id")
            if clean_outcome:
                cur = conn.execute(
                    "DELETE FROM attempt_logs WHERE problem_id = ? AND outcome = ?",
                    (problem_id, clean_outcome),
                )
            else:
                cur = conn.execute("DELETE FROM attempt_logs WHERE problem_id = ?", (problem_id,))
            deleted = int(cur.rowcount)
        elif norm_scope == "attempt":
            if attempt_id is None:
                raise ValueError("scope=attempt 需要提供 attempt_id")
            cur = conn.execute("DELETE FROM attempt_logs WHERE id = ?", (int(attempt_id),))
            deleted = int(cur.rowcount)
        elif norm_scope == "last":
            limit = max(1, min(100, int(last_n or 1)))
            where_parts: list[str] = []
            params: list[Any] = []
            if node_id:
                where_parts.append("node_id = ?")
                params.append(node_id)
            if problem_id:
                where_parts.append("problem_id = ?")
                params.append(problem_id)
            if clean_outcome:
                where_parts.append("outcome = ?")
                params.append(clean_outcome)
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            rows = conn.execute(
                f"SELECT id FROM attempt_logs {where_sql} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            ids = [int(r["id"]) for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                cur = conn.execute(f"DELETE FROM attempt_logs WHERE id IN ({placeholders})", ids)
                deleted = int(cur.rowcount)
            else:
                deleted = 0
        else:
            raise ValueError(f"不支持的清理范围 scope: {scope}")

    return {"deleted_count": deleted, "backup_path": backup_path}


def update_knowledge_node(
    node_id: str,
    *,
    name: str | None = None,
    chapter_id: str | None = None,
    chapter_label: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM knowledge_nodes WHERE id = ?", (node_id,)).fetchone()
        if not row:
            return None
        new_name = (name.strip()[:60] if name and name.strip() else row["name"])
        new_ch_id = (chapter_id.strip()[:24] if chapter_id and chapter_id.strip() else row["chapter_id"])
        new_ch_label = (chapter_label.strip()[:24] if chapter_label and chapter_label.strip() else row["chapter_label"])
        conn.execute(
            "UPDATE knowledge_nodes SET name = ?, chapter_id = ?, chapter_label = ? WHERE id = ?",
            (new_name, new_ch_id, new_ch_label, node_id),
        )
        updated = conn.execute("SELECT * FROM knowledge_nodes WHERE id = ?", (node_id,)).fetchone()
    return _row_to_node(updated) if updated else None


def delete_knowledge_node(
    node_id: str,
    *,
    reassign_to: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    with get_conn(db_path) as conn:
        existing = conn.execute("SELECT 1 FROM knowledge_nodes WHERE id = ?", (node_id,)).fetchone()
        if not existing:
            return {"deleted": False, "attempts_affected": 0, "problems_affected": 0}
        if reassign_to and reassign_to != node_id:
            target_ok = conn.execute("SELECT 1 FROM knowledge_nodes WHERE id = ?", (reassign_to,)).fetchone()
            if not target_ok:
                raise ValueError(f"目标转移节点不存在: {reassign_to}")
            att_cur = conn.execute("UPDATE attempt_logs SET node_id = ? WHERE node_id = ?", (reassign_to, node_id))
            prob_cur = conn.execute("UPDATE problems SET node_id = ? WHERE node_id = ?", (reassign_to, node_id))
        else:
            att_cur = conn.execute("DELETE FROM attempt_logs WHERE node_id = ?", (node_id,))
            prob_ids = [r["id"] for r in conn.execute("SELECT id FROM problems WHERE node_id = ?", (node_id,)).fetchall()]
            for pid in prob_ids:
                conn.execute("DELETE FROM attempt_logs WHERE problem_id = ?", (pid,))
                conn.execute("UPDATE chat_sessions SET active_problem_id = NULL WHERE active_problem_id = ?", (pid,))
            prob_cur = conn.execute("DELETE FROM problems WHERE node_id = ?", (node_id,))
        conn.execute("DELETE FROM knowledge_nodes WHERE id = ?", (node_id,))
    return {
        "deleted": True,
        "attempts_affected": int(att_cur.rowcount),
        "problems_affected": int(prob_cur.rowcount),
    }


def update_problem(
    problem_id: str,
    *,
    stem_md: str | None = None,
    official_solution_md: str | None = None,
    node_id: str | None = None,
    source: str | None = None,
    prereq_tags: list[str] | None = None,
    note_ids: list[str] | None = None,
    clear_cache: bool = False,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
        if not row:
            return None
        target_node = row["node_id"]
        if node_id:
            if not conn.execute("SELECT 1 FROM knowledge_nodes WHERE id = ?", (node_id,)).fetchone():
                raise ValueError(f"目标节点不存在: {node_id}")
            target_node = node_id

        new_stem = stem_md.strip() if stem_md is not None and stem_md.strip() else row["stem_md"]
        new_solution = (
            official_solution_md.strip()
            if official_solution_md is not None and official_solution_md.strip()
            else row["official_solution_md"]
        )
        # P2：题干或原版解析被改动后，旧的板书骨架/破题引导已失效，必须自动失效缓存
        content_changed = (new_stem != row["stem_md"]) or (new_solution != row["official_solution_md"])
        drop_cache = clear_cache or content_changed

        conn.execute(
            """
            UPDATE problems SET
              source = ?,
              node_id = ?,
              prereq_tags_json = ?,
              note_ids_json = ?,
              stem_md = ?,
              official_solution_md = ?,
              hint_json = ?,
              skeleton_json = ?
            WHERE id = ?
            """,
            (
                source.strip() if source is not None and source.strip() else row["source"],
                target_node,
                json.dumps(prereq_tags, ensure_ascii=False) if prereq_tags is not None else row["prereq_tags_json"],
                json.dumps(note_ids, ensure_ascii=False) if note_ids is not None else row["note_ids_json"],
                new_stem,
                new_solution,
                None if drop_cache else row["hint_json"],
                None if drop_cache else row["skeleton_json"],
                problem_id,
            ),
        )
        updated = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    return _row_to_problem(updated, include_official=False) if updated else None


def delete_problem(problem_id: str, db_path: Path | str | None = None) -> dict[str, Any]:
    with get_conn(db_path) as conn:
        att_cur = conn.execute("DELETE FROM attempt_logs WHERE problem_id = ?", (problem_id,))
        conn.execute("UPDATE chat_sessions SET active_problem_id = NULL WHERE active_problem_id = ?", (problem_id,))
        cur = conn.execute("DELETE FROM problems WHERE id = ?", (problem_id,))
    return {"deleted": cur.rowcount > 0, "attempts_deleted": int(att_cur.rowcount)}
