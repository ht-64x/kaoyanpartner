from __future__ import annotations

from backend.llm_client import parse_json_with_latex_repair
from backend.notes_loader import assemble_notes_for_problem, load_all_notes
from backend.prompts import build_xml_context


def test_notes_loader_parses_all_four_fields():
    all_notes = load_all_notes()
    assert len(all_notes) >= 13
    for nid in ("note-taylor-order", "note-equiv-rule", "note-var-int-split", "note-integral-symmetry"):
        note = all_notes[nid]
        assert note["title"]
        assert note["trigger"]
        assert note["formula"]
        assert note["counter"]


def test_cross_chapter_dynamic_note_assembly():
    md, matched = assemble_notes_for_problem(
        prereq_tags=["0/0型极限", "变限积分求导", "洛必达法则"],
        note_ids=["note-var-int-split", "note-taylor-order"],
        max_chapters=3,
    )
    chapters = {n["chapter_file"] for n in matched}
    assert len(chapters) >= 2
    assert len(chapters) <= 3
    assert "note-var-int-split" in md
    assert "note-taylor-order" in md


def test_xml_isolation_contains_all_five_blocks():
    xml = build_xml_context(
        problem="求极限",
        official_solution="答案 2",
        teacher_notes_md="笔记内容",
        user_memory="近3题卡壳",
        user_state="current_step_id=s1",
    )
    for tag in ("problem", "official_solution", "teacher_notes", "user_memory", "user_state"):
        assert f"<{tag}>" in xml
        assert f"</{tag}>" in xml


def test_latex_json_repair_handles_single_backslashes():
    broken = r'''```json
{
  "title": "定阶数",
  "key_formula": "\lim_{x \to 0} \frac{x - \sin x}{x^3} = \frac{1}{6}"
}
```'''
    obj = parse_json_with_latex_repair(broken)
    assert obj["title"] == "定阶数"
    assert r"\frac" in obj["key_formula"]
    assert r"\sin" in obj["key_formula"]


def test_notes_inverted_index_and_on_demand_injection(tmp_path):
    from backend.notes_loader import get_notes_index, search_notes_index

    md = (
        "# 测试索引章节\n\n"
        "## note-idx-arcsin | 反正弦三阶泰勒展开\n"
        "- **标签**: 泰勒展开, 0/0型极限\n"
        "- **触发特征 / 适用条件**: 出现 arcsin(x) - x\n"
        "- **核心公式 / 口诀**: $\\arcsin x = x + \\frac{x^3}{6} + o(x^3)$\n"
        "- **典型反例**: 不要误写成减号\n\n"
        "## note-idx-matrix | 矩阵秩的不等式\n"
        "- **标签**: 线性代数, 矩阵的秩\n"
        "- **触发特征 / 适用条件**: 涉及 AB 乘积的秩\n"
        "- **核心公式 / 口诀**: $r(AB) \\le \\min(r(A), r(B))$\n"
        "- **典型反例**: 不可逆时不可随意消去\n"
    )
    (tmp_path / "idx_test.md").write_text(md, encoding="utf-8")

    idx = get_notes_index(tmp_path)
    assert len(idx.notes_by_id) == 2
    assert (tmp_path / "_index.json").exists()

    hits = search_notes_index("arcsin", limit=5, include_body=False, notes_dir=tmp_path)
    assert len(hits) == 1
    assert hits[0]["id"] == "note-idx-arcsin"
    assert "formula" not in hits[0]

    _, matched = assemble_notes_for_problem(
        prereq_tags=["0/0型极限"],
        note_ids=[],
        problem_stem=r"求 \lim_{x\to 0} \frac{\arcsin x - x}{x^3}",
        max_notes=1,
        notes_dir=tmp_path,
    )
    assert len(matched) == 1
    assert matched[0]["id"] == "note-idx-arcsin"
