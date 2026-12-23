from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "frontend" / "app.js"


def _run_node_helper_harness(script_body: str) -> dict:
    """Extract pure helper functions block from frontend/app.js and execute them in Node.js."""
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");

const startIdx = src.indexOf("function encodeAssetPath(");
const endIdx = src.indexOf("function setRichMathContent(");
if (startIdx < 0 || endIdx < 0 || endIdx <= startIdx) {
  throw new Error("Could not locate helper function range in app.js");
}
const helpersBlock = src.slice(startIdx, endIdx);
const sandbox = { console, window: {} };
vm.runInNewContext(helpersBlock + "\n" + process.argv[2], sandbox);
"""
    proc = subprocess.run(
        ["node", "-e", harness, str(APP_JS), script_body],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_frontend_app_js_syntax():
    proc = subprocess.run(["node", "--check", str(APP_JS)], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr


def test_wrap_bare_latex_and_md_to_safe_html_regressions():
    checks = r"""
const out = {
  bold: wrapBareLatex("a = \\sin(x) + \\cos(x) **bold**"),
  whenProse: wrapBareLatex("e^{x} - 1 \\sim x, when x->0"),
  notePrefix: wrapBareLatex("Note: \\lim_{x\\to 0} f(x) = 1"),
  winPath: wrapBareLatex("路径 C:\\Users\\lenovo\\test 不应被包公式"),
  spacedMath: mdToSafeHtml("计算 $ a_1 + b_2 $ 的值"),
  currency: mdToSafeHtml("价格是 $5 and $10 美元"),
  xss: mdToSafeHtml("<img src=x onerror=alert(1)><script>alert(1)</script>"),
  dsml: mdToSafeHtml("<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name=\"search\"></｜｜DSML｜｜ calls>正常回答"),
  boldHtml: mdToSafeHtml("推导 a = \\sin(x) + \\cos(x) **重点结论**"),
  assetPath: encodeAssetPath("problems/27张宇 #1/p 01%a.jpg"),
  httpUrl: encodeAssetPath("https://example.com/a/b.png"),
};
console.log(JSON.stringify(out));
"""
    res = _run_node_helper_harness(checks)

    # P1-6: bold, prose, Note prefix, Windows paths must NOT be corrupted
    assert "**bold**" in res["bold"]
    assert "$**bold**" not in res["bold"] and "**bold**$" not in res["bold"]
    assert "when x->0" in res["whenProse"]
    assert not res["whenProse"].endswith("when x->0$")
    assert res["notePrefix"].startswith("Note: $")
    assert "$" not in res["winPath"]

    # Spaced inline math must not get mangled by Markdown underscores
    assert "<em>" not in res["spacedMath"]
    assert "$a_1 + b_2$" in res["spacedMath"]

    # Currency must not become math
    assert "$5 and $10" in res["currency"]

    # XSS escaped
    assert "<script>" not in res["xss"]
    assert "onerror=" not in res["xss"] or "&lt;img" in res["xss"]
    assert "&lt;script&gt;" in res["xss"]

    # DSML markup stripped on display
    assert "DSML" not in res["dsml"]
    assert "正常回答" in res["dsml"]

    # Bold preserved in full mdToSafeHtml
    assert "<strong>重点结论</strong>" in res["boldHtml"]

    # P2-16: asset URL encoding preserves `/` and encodes `#`, `%`, spaces, Chinese
    assert "%23" in res["assetPath"]
    assert "%25" in res["assetPath"]
    assert "%20" in res["assetPath"]
    assert res["assetPath"].startswith("problems/")
    assert res["httpUrl"] == "https://example.com/a/b.png"


def test_frontend_security_and_race_guards_present():
    src = APP_JS.read_text(encoding="utf-8")
    assert "cacheSettingsSafely" in src
    assert "delete clean.llm_api_key" in src
    assert "writeLocal(STORAGE_KEYS.settings, JSON.stringify(cfg))" not in src
    assert "writeLocal(STORAGE_KEYS.settings, JSON.stringify(res.settings" not in src
    assert "importPollSeq" in src
    assert "boardLoadSeq" in src
    assert "encodeAssetPath" in src
