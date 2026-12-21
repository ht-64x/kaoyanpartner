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
