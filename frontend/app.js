/* =====================================================
   研数 AI · 正式前端（对接 FastAPI + 离线 KaTeX）
   零 mock 数据 · 严守极简两栏与无冗余控件红线
   ===================================================== */

(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function genSessionId() {
    return "s-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 7);
  }

  const STORAGE_KEYS = {
    theme: "ys_theme",
    settings: "ys_settings_cache",
    activeSession: "ys_active_session_id",
    boardRatio: "ys_board_ratio",
  };

  function safeStorageGet(key, fallback = null) {
    try {
      if (typeof localStorage === "undefined") return fallback;
      const val = localStorage.getItem(key);
      return val !== null ? val : fallback;
    } catch (_e) {
      return fallback;
    }
  }

  function safeStorageSet(key, value) {
    try {
      if (typeof localStorage === "undefined") return false;
      if (value === null || value === undefined || value === "") localStorage.removeItem(key);
      else localStorage.setItem(key, String(value));
      return true;
    } catch (_e) {
      return false;
    }
  }

  function safeStorageRemove(key) {
    try {
      if (typeof localStorage !== "undefined") localStorage.removeItem(key);
    } catch (_e) {}
  }

  function cacheSettingsSafely(cfg) {
    if (!cfg || typeof cfg !== "object") return;
    const clean = Object.assign({}, cfg);
    delete clean.llm_api_key;
    writeLocal(STORAGE_KEYS.settings, JSON.stringify(clean));
  }

  function readLocal(key, fallback = null) {
    return safeStorageGet(key, fallback);
  }

  function writeLocal(key, value) {
    safeStorageSet(key, value);
  }

  const NEW_CHAT_SENTINEL = "__new__";

  const REASONING_LEVELS = [
    { value: "off", label: "关闭", badge: "关闭 · 极速直答", desc: "不附带额外推理预算，响应最快，适合纯查笔记与简单问答。" },
    { value: "low", label: "低", badge: "低 · 轻度思考", desc: "轻度链式思考，兼顾速度与基本验算，适合常规计算题。" },
    { value: "medium", label: "中", badge: "中 · 均衡推理", desc: "均衡思考深度与响应速度，适合大多数考研真题拆解与日常答疑。" },
    { value: "high", label: "高", badge: "高 · 深度推理", desc: "显著延长内部推演与验算步骤，适合中值定理、跨章综合与难题。" },
    { value: "xhigh", label: "极高", badge: "极高 · 极限攻坚", desc: "最大推理预算（若模型不支持 xhigh 将自动平滑降级为 high），适合压轴证明题。" },
  ];

  const state = {
    sessionId: (() => {
      const saved = readLocal(STORAGE_KEYS.activeSession);
      return saved && saved !== NEW_CHAT_SENTINEL ? saved : genSessionId();
    })(),
    sessions: [],
    activeView: "chat",
    messages: [],
    sending: false,
    loadingBoard: false,
    submittingAttempt: false,
    pendingUpload: null, // { imagePath, url, filename, intent }
    boardProblem: null,
    lastBoardProblem: null, // 收起板书后保留最后一道板书题，支持随时重新展开
    boardSkeleton: null,
    boardNotes: [],
    boardHint: null,
    boardOfficial: null,
    showHint: false,
    showOfficial: false,
    activeStepId: null,
    recentProblemIds: [],
    pendingReviewOutcome: null, // 'warn' | 'bad'
    mapData: null,
    mapFilter: "all",
    selectedNodeId: null,
    theme: "light",
    reasoningEffort: "medium",
    importKind: "textbook", // "textbook" | "problemset"
    importFile: null,
  };

  let sessionLoadSeq = 0;

  let toastTimer = null;
  let toastHideTimer = null;
  function showToast(text) {
    const el = $("toast");
    el.textContent = text;
    clearTimeout(toastTimer);
    clearTimeout(toastHideTimer);
    el.classList.remove("hidden", "is-hiding");
    toastTimer = setTimeout(() => {
      el.classList.add("is-hiding");
      toastHideTimer = setTimeout(() => el.classList.add("hidden"), 230);
    }, 2400);
  }

  function openModal(id) {
    const bd = typeof id === "string" ? $(id) : id;
    if (!bd) return;
    bd.classList.remove("hidden", "is-leaving");
    bd.classList.add("is-entering");
    requestAnimationFrame(() => {
      requestAnimationFrame(() => bd.classList.remove("is-entering"));
    });
  }

  function closeModal(id) {
    const bd = typeof id === "string" ? $(id) : id;
    if (!bd || bd.classList.contains("hidden")) return;
    if (bd.id === "modal-import") {
      importPollSeq += 1;
    }
    bd.classList.add("is-leaving");
    setTimeout(() => {
      bd.classList.add("hidden");
      bd.classList.remove("is-leaving", "is-entering");
    }, 210);
  }

  function encodeAssetPath(relPath) {
    const raw = String(relPath || "").trim();
    if (!raw) return "";
    if (/^(?:https?:|data:|blob:)/i.test(raw)) return raw;
    const normalized = raw.replace(/\\/g, "/").replace(/^\/+/, "");
    return normalized
      .split("/")
      .map((seg) => encodeURIComponent(seg))
      .join("/");
  }

  function stripLeakedToolMarkup(rawText) {
    let s = String(rawText || "");
    if (!s) return s;
    s = s.replace(
      /<\s*[｜|]{1,2}\s*DSML\s*[｜|]{1,2}[\s\S]*?(?:<\/\s*[｜|]{1,2}\s*DSML\s*[｜|]{1,2}[^>]*>|$)/gi,
      ""
    );
    s = s.replace(/<\/?\s*[｜|]{1,2}\s*DSML\s*[｜|]{1,2}[^>]*>/gi, "");
    return s;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // =====================================================
  // 安全 Markdown + 离线 KaTeX 渲染器
  // =====================================================
  function renderMathIn(el) {
    if (!el || typeof window.renderMathInElement !== "function") return;
    try {
      window.renderMathInElement(el, {
        delimiters: [
          { left: "$$", right: "$$", display: true },
          { left: "$", right: "$", display: false },
          { left: "\\[", right: "\\]", display: true },
          { left: "\\(", right: "\\)", display: false },
        ],
        throwOnError: false,
        strict: false,
      });
    } catch (_err) {
      // 忽略单处公式容错
    }
  }

  function wrapBareLatex(segment) {
    // 兜底修复模型在正文/goal 中漏写 $...$ 的裸 LaTeX 片段
    // 绝不吞并 Markdown **加粗**、`行内代码`、英文长句或 Windows 路径
    if (!segment || !segment.includes("\\")) return segment;
    const PROSE_WORDS_RE =
      /(?:^|[\s,;:])(?:when|where|if|then|since|note|for|with|let|and|or|that|this|which|because|therefore|hence|thus|such|from|into|here|there|given|find|prove|show|compute|evaluate)\b/i;

    // 先按 Markdown 粗体/行内代码/明显英文前缀标点拆段，避免裸 LaTeX 跨过 ** 或 "Note: "
    return segment
      .split(/(\*\*|`|[A-Za-z]{2,}:\s+)/g)
      .map((chunk) => {
        if (!chunk || chunk === "**" || chunk === "`" || /^[A-Za-z]{2,}:\s+$/.test(chunk)) {
          return chunk;
        }
        if (!chunk.includes("\\")) return chunk;
        return chunk.replace(
          /[A-Za-z0-9\\{}()\[\]^_+\-*/=<>.,:|!' ]*\\[a-zA-Z]{2,}[A-Za-z0-9\\{}()\[\]^_+\-*/=<>.,:|!' ]*/g,
          (raw) => {
            const trimmed = raw.trim();
            if (!trimmed || !/\\[a-zA-Z]{2,}/.test(trimmed)) return raw;
            // 跳过 Windows 文件路径（如 C:\Users\...）
            if (/[A-Za-z]:\\/.test(trimmed)) return raw;
            const lead = raw.slice(0, raw.indexOf(trimmed));
            const trail = raw.slice(raw.indexOf(trimmed) + trimmed.length);

            // 若片段末尾拖带了 ", when x->0" / " where ..." 等英文说明，切回末尾非公式文字
            let core = trimmed;
            let suffixProse = "";
            const proseSplit = core.match(/([,;:]?\s+(?:when|where|if|then|since|for|with|and|or|whereby|such\s+that)\b[\s\S]*)$/i);
            if (proseSplit && /\\[a-zA-Z]{2,}/.test(core.slice(0, proseSplit.index))) {
              suffixProse = proseSplit[1];
              core = core.slice(0, proseSplit.index).trimEnd();
            }

            // 同样剥离前导普通英文说明词（如 "if \lim..."）
            let prefixProse = "";
            const leadProse = core.match(/^((?:if|when|where|since|let|for|then|note)\s+)/i);
            if (leadProse && /\\[a-zA-Z]{2,}/.test(core.slice(leadProse[1].length))) {
              prefixProse = leadProse[1];
              core = core.slice(leadProse[1].length).trimStart();
            }

            const strippedCmds = core.replace(/\\[a-zA-Z]+/g, "");
            if (/[A-Za-z]{4,}\s+[A-Za-z]{3,}/.test(strippedCmds) || PROSE_WORDS_RE.test(strippedCmds)) {
              return raw;
            }
            if (!core || !/\\[a-zA-Z]{2,}/.test(core)) return raw;

            // 剥离尾部不属于公式的英文句点/逗号/冒号（保持括弧配对）
            const cleanEnd = core.replace(/[.,;:]+$/, (p) => {
              return p.length > 0 && !/[\}\)]$/.test(core.slice(0, -p.length)) ? p : "";
            });
            const tailPunct = core.slice(cleanEnd.length);
            return `${lead}${prefixProse}$${cleanEnd}$${tailPunct}${suffixProse}${trail}`;
          }
        );
      })
      .join("");
  }

  function mdToSafeHtml(rawText) {
    const text = stripLeakedToolMarkup(rawText).replace(/\r\n/g, "\n");
    const codeTokens = [];
    const mathTokens = [];

    // 1. 先保护代码块与行内代码，避免代码中的 $ 被误提取为 LaTeX
    let protectedText = text.replace(/```[^\n]*\n([\s\S]*?)```/g, (_m, code) => {
      const idx = codeTokens.length;
      codeTokens.push({ block: true, code });
      return `@@CODE_${idx}@@`;
    });
    protectedText = protectedText.replace(/`([^`\n]+)`/g, (_m, code) => {
      const idx = codeTokens.length;
      codeTokens.push({ block: false, code });
      return `@@CODE_${idx}@@`;
    });

    // 2. 保护已有 LaTeX 公式块，避免 Markdown 转换破坏 _ / * / \
    // 兼容 "$ a_1 + b_2 $" 这类内侧带空格的公式，同时不误伤 "$5 and $10" 这类货币文本
    const looksLikeSpacedMath = (inner) => {
      const t = inner.trim();
      if (!t) return false;
      if (/[\\_^={}]/.test(t)) return true;
      if (/[+\-*/=<>]/.test(t) && !/^\d+(?:\.\d+)?\s+[a-zA-Z]{2,}/.test(t)) return true;
      return false;
    };

    protectedText = protectedText.replace(
      /(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$(?!\s)(?:\\.|[^$\\\n])+(?<!\s)\$|\$\s+(?:\\.|[^$\\\n])+?\s+\$)/g,
      (match) => {
        if (match.startsWith("$ ") && match.endsWith(" $")) {
          const inner = match.slice(1, -1);
          if (!looksLikeSpacedMath(inner)) return match;
          const idx = mathTokens.length;
          mathTokens.push(`$${inner.trim()}$`);
          return `@@MATH_${idx}@@`;
        }
        // 避免误伤 "$5 and $10" 这种货币组合（无空格开头的 "$5 and $10" 会从第一个 $ 匹配到第二个 $）
        if (match.startsWith("$") && !match.startsWith("$$") && /^\$\d+(?:\.\d+)?\s+[A-Za-z\u4e00-\u9fa5]/.test(match)) {
          return match;
        }
        const idx = mathTokens.length;
        mathTokens.push(match);
        return `@@MATH_${idx}@@`;
      }
    );

    // 2.5 对尚未包裹 $...$ 的裸 LaTeX 片段按行安全补包（跳过已保护的 @@CODE/@@MATH 占位符）
    protectedText = protectedText
      .split(/(@@(?:CODE|MATH)_\d+@@)/g)
      .map((part) => (/^@@(?:CODE|MATH)_\d+@@$/.test(part) ? part : wrapBareLatex(part)))
      .join("");
    protectedText = protectedText.replace(
      /(\$(?!\s)(?:\\.|[^$\\\n])+(?<!\s)\$)/g,
      (match) => {
        const idx = mathTokens.length;
        mathTokens.push(match);
        return `@@MATH_${idx}@@`;
      }
    );

    const inlineFmt = (line) => {
      let h = escapeHtml(line);
      h = h.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
      h = h.replace(/(^|[^*])\*([^*\n]+?)\*(?!\*)/g, "$1<em>$2</em>");
      return h;
    };

    // 3. 逐行支持标题、无序/有序列表与段落换行
    const lines = protectedText.split("\n");
    const out = [];
    let listTag = null;
    const closeList = () => {
      if (listTag) {
        out.push(`</${listTag}>`);
        listTag = null;
      }
    };

    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      const ulMatch = line.match(/^\s*[-*•]\s+(.+)$/);
      const olMatch = line.match(/^\s*\d+[.、]\s+(.+)$/);

      if (hMatch) {
        closeList();
        out.push(`<div class="md-h">${inlineFmt(hMatch[2])}</div>`);
      } else if (ulMatch) {
        if (listTag !== "ul") {
          closeList();
          listTag = "ul";
          out.push(`<ul class="md-list">`);
        }
        out.push(`<li>${inlineFmt(ulMatch[1])}</li>`);
      } else if (olMatch) {
        if (listTag !== "ol") {
          closeList();
          listTag = "ol";
          out.push(`<ol class="md-list">`);
        }
        out.push(`<li>${inlineFmt(olMatch[1])}</li>`);
      } else {
        closeList();
        if (line.trim() === "") {
          if (out.length > 0 && out[out.length - 1] !== "<br/>") out.push("<br/>");
        } else {
          if (
            out.length > 0 &&
            !out[out.length - 1].endsWith("</div>") &&
            !out[out.length - 1].endsWith("</ul>") &&
            !out[out.length - 1].endsWith("</ol>") &&
            out[out.length - 1] !== "<br/>"
          ) {
            out.push("<br/>");
          }
          out.push(inlineFmt(line));
        }
      }
    }
    closeList();

    let html = out.join("");
    html = html.replace(/@@MATH_(\d+)@@/g, (_m, idx) => escapeHtml(mathTokens[Number(idx)]));
    html = html.replace(/@@CODE_(\d+)@@/g, (_m, idx) => {
      const item = codeTokens[Number(idx)];
      if (!item) return "";
      return item.block
        ? `<pre class="md-code-block">${escapeHtml(item.code.replace(/\n$/, ""))}</pre>`
        : `<code>${escapeHtml(item.code)}</code>`;
    });
    return html;
  }

  function setRichMathContent(el, rawText) {
    if (!el) return;
    el.innerHTML = mdToSafeHtml(rawText);
    renderMathIn(el);
  }

  function setLatexFormula(el, rawFormula) {
    if (!el) return;
    const raw = String(rawFormula || "").trim();
    if (!raw) {
      el.textContent = "";
      return;
    }
    if (typeof window.katex !== "undefined" && !raw.includes("$")) {
      try {
        window.katex.render(raw, el, { displayMode: true, throwOnError: false, strict: false });
        return;
      } catch (_e) {
        // fallback below
      }
    }
    setRichMathContent(el, raw);
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, options);
    if (!resp.ok) {
      let detail = `请求失败 (${resp.status})`;
      try {
        const body = await resp.json();
        detail = body.detail || detail;
      } catch (_e) {
        // ignore
      }
      throw new Error(detail);
    }
    return resp.json();
  }

  // =====================================================
  // 视图切换与角标
  // =====================================================
  function switchView(viewName) {
    if (!viewName || !document.getElementById(`view-${viewName}`)) return;
    state.activeView = viewName;
    document.querySelectorAll(".side-item[data-view]").forEach((btn) => {
      const active = btn.dataset.view === viewName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".view").forEach((sec) => {
      sec.classList.toggle("is-active", sec.id === `view-${viewName}`);
    });
    renderSessionList();
    if (viewName === "map") {
      loadAndRenderMap();
    }
  }

  function updateNavBadge(redCount) {
    const badge = $("nav-red-badge");
    const n = Number(redCount || 0);
    badge.textContent = String(n);
    badge.classList.toggle("hidden", n <= 0);
  }

  // =====================================================
  // 交互式板书
  // =====================================================
  function rememberProblemId(pid) {
    if (!pid) return;
    state.recentProblemIds = state.recentProblemIds.filter((x) => x !== pid);
    state.recentProblemIds.push(pid);
    if (state.recentProblemIds.length > 12) {
      state.recentProblemIds = state.recentProblemIds.slice(-12);
    }
  }

  let boardCloseTimer = null;
  function applyBoardWidthRatio(ratio) {
    const layout = $("chat-layout");
    if (!layout) return;
    const num = Number(ratio);
    const clamped = Number.isFinite(num) ? Math.min(0.68, Math.max(0.28, num)) : 0.48;
    layout.style.setProperty("--board-w", `${(clamped * 100).toFixed(2)}%`);
  }

  function renderBoardReopenBar() {
    const bar = $("board-reopen-bar");
    if (!bar) return;
    if (state.boardProblem || !state.lastBoardProblem || !state.lastBoardProblem.id) {
      bar.classList.add("hidden");
      return;
    }
    const label = state.lastBoardProblem.source
      ? `重新展开板书 · ${state.lastBoardProblem.source}`
      : "重新展开交互式板书";
    $("board-reopen-text").textContent = label;
    bar.classList.remove("hidden");
  }

  function openBoardWithData(problem, skeleton, matchedNotes) {
    clearTimeout(boardCloseTimer);
    state.boardProblem = problem;
    state.lastBoardProblem = problem
      ? {
          id: problem.id,
          source: problem.source || "",
          node_id: problem.node_id || "",
          stem_md: problem.stem_md || "",
          is_isomorphic: Boolean(problem.is_isomorphic),
        }
      : null;
    rememberProblemId(problem?.id);
    state.boardSkeleton = skeleton || { steps: [] };
    state.boardNotes = matchedNotes || [];
    state.boardHint = null;
    state.boardOfficial = null;
    state.showHint = false;
    state.showOfficial = false;
    state.pendingReviewOutcome = null;
    state.activeStepId = (state.boardSkeleton.steps && state.boardSkeleton.steps[0]?.step_id) || null;
    $("review-drawer").classList.add("hidden");

    const savedRatio = parseFloat(readLocal(STORAGE_KEYS.boardRatio, "0.48"));
    applyBoardWidthRatio(savedRatio);
    $("chat-layout").classList.remove("is-closing-board");
    $("board-pane").classList.remove("hidden");
    $("board-resizer").classList.remove("hidden");
    renderBoardContent();
    // 强制回流后同步添加 has-board，既保留平滑展开动画又避免 rAF 延迟/竞态
    void $("board-pane").offsetWidth;
    $("chat-layout").classList.add("has-board");
    renderAnchorChip();
    renderBoardReopenBar();
  }

  let boardLoadSeq = 0;
  let importPollSeq = 0;

  async function requestBoardForProblem(problemId) {
    if (!problemId) return;
    const reqSeq = ++boardLoadSeq;
    const originSessionId = state.sessionId;
    state.loadingBoard = true;
    showToast("正在加载分步交互式板书...");
    try {
      const data = await apiFetch(`/api/problems/${encodeURIComponent(problemId)}/board`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force_refresh: false, session_id: originSessionId }),
      });
      if (reqSeq !== boardLoadSeq || state.sessionId !== originSessionId) return;
      switchView("chat");
      openBoardWithData(data.problem, data.skeleton, data.matched_notes);
      showToast(data.cached ? "已展开缓存的交互式板书" : "已在左侧生成交互式板书");
    } catch (err) {
      if (reqSeq === boardLoadSeq) {
        showToast(`板书生成失败：${err.message}`);
      }
    } finally {
      if (reqSeq === boardLoadSeq) {
        state.loadingBoard = false;
      }
    }
  }

  function closeBoard(opts = {}) {
    const layout = $("chat-layout");
    const pane = $("board-pane");
    const resizer = $("board-resizer");
    const hadBoard = Boolean(state.boardProblem) || layout.classList.contains("has-board");

    if (opts && opts.clearLast) {
      state.lastBoardProblem = null;
    } else if (state.boardProblem) {
      state.lastBoardProblem = {
        id: state.boardProblem.id,
        source: state.boardProblem.source || "",
        node_id: state.boardProblem.node_id || "",
        stem_md: state.boardProblem.stem_md || "",
        is_isomorphic: Boolean(state.boardProblem.is_isomorphic),
      };
    }

    state.boardProblem = null;
    state.boardSkeleton = null;
    state.boardNotes = [];
    state.boardHint = null;
    state.boardOfficial = null;
    state.activeStepId = null;
    state.showHint = false;
    state.showOfficial = false;
    state.pendingReviewOutcome = null;
    $("review-drawer").classList.add("hidden");
    renderAnchorChip();
    renderBoardReopenBar();

    if (!hadBoard) {
      layout.classList.remove("has-board", "is-closing-board");
      pane.classList.add("hidden");
      resizer.classList.add("hidden");
      return;
    }

    clearTimeout(boardCloseTimer);
    layout.classList.add("is-closing-board");
    boardCloseTimer = setTimeout(() => {
      layout.classList.remove("has-board", "is-closing-board");
      pane.classList.add("hidden");
      resizer.classList.add("hidden");
    }, 280);
  }

  function renderBoardAuxPanels() {
    $("btn-toggle-hint").classList.toggle("is-active", state.showHint);
    $("btn-toggle-official").classList.toggle("is-active", state.showOfficial);

    const hintEl = $("board-hint");
    hintEl.classList.toggle("hidden", !state.showHint);
    if (state.showHint) {
      if (!state.boardHint) {
        hintEl.innerHTML = `<span class="muted-small">正在生成破题 3 行引导...</span>`;
      } else {
        hintEl.innerHTML =
          `<div><strong>【信号词】</strong>${mdToSafeHtml(state.boardHint.signal)}</div>` +
          `<div><strong>【匹配方法】</strong>${mdToSafeHtml(state.boardHint.method)}</div>` +
          `<div><strong>【起步一问】</strong>${mdToSafeHtml(state.boardHint.question)}</div>`;
        renderMathIn(hintEl);
      }
    }

    const offEl = $("board-official");
    offEl.classList.toggle("hidden", !state.showOfficial);
    if (state.showOfficial) {
      if (!state.boardOfficial) {
        offEl.innerHTML = `<span class="muted-small">正在加载老师原版解析...</span>`;
      } else {
        offEl.innerHTML = `<strong>老师原版解析：</strong>${mdToSafeHtml(state.boardOfficial)}`;
        renderMathIn(offEl);
      }
    }
  }

  function syncActiveStepCards() {
    const listEl = $("board-steps");
    if (!listEl) return;
    listEl.querySelectorAll(".step-card").forEach((el) => {
      const isNow = Boolean(state.activeStepId) && el.dataset.stepId === state.activeStepId;
      el.classList.toggle("is-active", isNow);
      const headBtn = el.querySelector(".step-head");
      const tagEl = el.querySelector(".step-tag");
      if (headBtn) headBtn.setAttribute("aria-expanded", String(isNow));
      if (tagEl) tagEl.textContent = isNow ? "正在追问" : "点此聚焦";
    });
  }

  function renderBoardContent() {
    const prob = state.boardProblem;
    if (!prob) return;

    $("board-source").textContent = prob.source || "";
    $("board-iso-badge").classList.toggle("hidden", !prob.is_isomorphic);

    const stemEl = $("board-stem");
    const stemText = String(prob.stem_md || "").trim();
    const hasCleanText = stemText.length >= 6 && !stemText.includes("请查看题目截图");
    setRichMathContent(stemEl, stemText);
    if (prob.stem_image) {
      const imgUrl = `/data/images/${encodeAssetPath(prob.stem_image)}`;
      if (!hasCleanText) {
        const img = document.createElement("img");
        img.src = imgUrl;
        img.alt = "题目截图";
        stemEl.appendChild(img);
      } else {
        const toggleBtn = document.createElement("button");
        toggleBtn.type = "button";
        toggleBtn.className = "board-ref-toggle";
        toggleBtn.textContent = "查看原卷页面（核对原图）";
        const refImg = document.createElement("img");
        refImg.src = imgUrl;
        refImg.alt = "原卷页面参考";
        refImg.className = "board-ref-img hidden";
        refImg.loading = "lazy";
        toggleBtn.addEventListener("click", () => {
          const willShow = refImg.classList.contains("hidden");
          refImg.classList.toggle("hidden", !willShow);
          toggleBtn.textContent = willShow ? "收起原卷页面" : "查看原卷页面（核对原图）";
        });
        stemEl.appendChild(toggleBtn);
        stemEl.appendChild(refImg);
      }
    }

    const concWrap = $("board-conclusions");
    if (state.boardNotes && state.boardNotes.length > 0) {
      concWrap.classList.remove("hidden");
      concWrap.innerHTML = state.boardNotes
        .map((n) => `<button type="button" class="conc-pill" data-note-id="${escapeHtml(n.id)}">《${escapeHtml(n.title)}》</button>`)
        .join("");
      concWrap.querySelectorAll(".conc-pill").forEach((btn) => {
        btn.addEventListener("click", () => openNoteModal(btn.dataset.noteId));
      });
      renderMathIn(concWrap);
    } else {
      concWrap.classList.add("hidden");
    }

    renderBoardAuxPanels();

    const steps = (state.boardSkeleton && state.boardSkeleton.steps) || [];
    // 若板书刷新后旧 activeStepId 已不存在于新步骤，清空失效聚焦避免错步追问
    if (state.activeStepId && !steps.some((s, i) => (s.step_id || `s${i + 1}`) === state.activeStepId)) {
      state.activeStepId = (steps[0] && (steps[0].step_id || "s1")) || null;
      renderAnchorChip();
    }
    const listEl = $("board-steps");
    listEl.innerHTML = "";
    steps.forEach((step, idx) => {
      const sid = step.step_id || `s${idx + 1}`;
      const active = sid === state.activeStepId;
      const isNote = (step.basis || "").includes("笔记");
      const card = document.createElement("div");
      card.className = `step-card ${active ? "is-active" : ""}`;
      card.innerHTML = `
        <button type="button" class="step-head" aria-expanded="${active}">
          <span class="step-head-left">
            <span class="step-badge">Step ${idx + 1}</span>
            <span class="step-title">${escapeHtml(step.title || "")}</span>
          </span>
          <span class="step-tag">${active ? "正在追问" : "点此聚焦"}</span>
        </button>
      `;
      card.querySelector(".step-head").addEventListener("click", () => {
        state.activeStepId = sid;
        syncActiveStepCards();
        renderAnchorChip();
      });

      card.dataset.stepId = sid;
      const bodyWrap = document.createElement("div");
      bodyWrap.className = "step-body-wrap";
      const bodyInner = document.createElement("div");
      bodyInner.className = "step-body-inner";
      const body = document.createElement("div");
      body.className = "step-body";
      const goalP = document.createElement("p");
      goalP.className = "step-goal";
      setRichMathContent(goalP, step.goal || "");
      const formulaDiv = document.createElement("div");
      formulaDiv.className = "step-formula";
      setLatexFormula(formulaDiv, step.key_formula || "");
      const basisSpan = document.createElement("span");
      basisSpan.className = `step-basis ${isNote ? "" : "is-regular"}`;
      basisSpan.textContent = step.basis || "常规变形";
      body.appendChild(goalP);
      body.appendChild(formulaDiv);
      body.appendChild(basisSpan);
      bodyInner.appendChild(body);
      bodyWrap.appendChild(bodyInner);
      card.appendChild(bodyWrap);
      listEl.appendChild(card);
    });
  }

  function renderAnchorChip() {
    const bar = $("anchor-chip-bar");
    if (!state.boardProblem || !state.activeStepId) {
      bar.classList.add("hidden");
      return;
    }
    const steps = (state.boardSkeleton && state.boardSkeleton.steps) || [];
    const idx = steps.findIndex((s) => s.step_id === state.activeStepId);
    const step = steps[idx];
    if (!step) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    $("anchor-chip-text").textContent = `正在追问：Step ${idx + 1} · ${step.title}`;
  }

  async function toggleHint() {
    if (!state.boardProblem) return;
    const targetProbId = state.boardProblem.id;
    state.showHint = !state.showHint;
    renderBoardAuxPanels();
    if (state.showHint && !state.boardHint) {
      try {
        const res = await apiFetch(`/api/problems/${encodeURIComponent(targetProbId)}/hint`, {
          method: "POST",
        });
        if (!state.boardProblem || state.boardProblem.id !== targetProbId) return;
        state.boardHint = res.hint;
        renderBoardAuxPanels();
      } catch (err) {
        if (state.boardProblem && state.boardProblem.id === targetProbId) {
          state.showHint = false;
          renderBoardAuxPanels();
        }
        showToast(`破题引导加载失败：${err.message}`);
      }
    }
  }

  async function toggleOfficial() {
    if (!state.boardProblem) return;
    const targetProbId = state.boardProblem.id;
    state.showOfficial = !state.showOfficial;
    renderBoardAuxPanels();
    if (state.showOfficial && !state.boardOfficial) {
      try {
        const res = await apiFetch(`/api/problems/${encodeURIComponent(targetProbId)}/official`);
        if (!state.boardProblem || state.boardProblem.id !== targetProbId) return;
        state.boardOfficial = res.official_solution_md;
        renderBoardAuxPanels();
      } catch (err) {
        if (state.boardProblem && state.boardProblem.id === targetProbId) {
          state.showOfficial = false;
          renderBoardAuxPanels();
        }
        showToast(`官方解析加载失败：${err.message}`);
      }
    }
  }

  // =====================================================
  // 10 秒零摩擦三步入库
  // =====================================================
  function setFeedbackBtnsDisabled(disabled) {
    document.querySelectorAll(".fb-btn").forEach((b) => {
      b.disabled = disabled;
    });
    const confirmBtn = $("btn-review-confirm");
    if (confirmBtn) confirmBtn.disabled = disabled;
  }

  async function handleBoardFeedback(outcome) {
    if (!state.boardProblem || state.submittingAttempt) return;
    const prob = state.boardProblem;

    // 独立做对 / 纯粗心：一键直交
    if (outcome === "ok" || outcome === "careless") {
      state.submittingAttempt = true;
      setFeedbackBtnsDisabled(true);
      try {
        const res = await apiFetch("/api/attempts", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            problem_id: prob.id,
            node_id: prob.node_id,
            outcome,
          }),
        });
        updateNavBadge(res.red_count);
        if (outcome === "careless") {
          showToast("已拦截纯粗心/笔误：不入错点地图，不扣健康分");
        } else {
          showToast(`已记录「独立做对」· 当前健康度 ${res.health.display_pct}`);
        }
        $("review-drawer").classList.add("hidden");
      } catch (err) {
        showToast(`提交失败：${err.message}`);
      } finally {
        state.submittingAttempt = false;
        setFeedbackBtnsDisabled(false);
      }
      return;
    }

    // 看提示做出 / 仍然卡壳：展开轻量归因抽屉并调 AI 自动预填
    state.pendingReviewOutcome = outcome;
    $("review-drawer-title").textContent =
      outcome === "warn" ? "看提示做出 · 1 秒确认归因" : "仍然卡壳 · 1 秒确认归因";
    $("review-reason").value = "";
    $("review-reason").placeholder = "AI 正在根据刚才对话自动提炼死因...";
    $("review-drawer").classList.remove("hidden");

    try {
      const sug = await apiFetch(`/api/problems/${encodeURIComponent(prob.id)}/suggest-review`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: state.sessionId }),
      });
      if (state.pendingReviewOutcome === outcome && state.boardProblem?.id === prob.id) {
        $("review-stage").value = sug.stuck_stage || "思路转化卡壳";
        $("review-reason").value = sug.one_line_reason || "";
        $("review-reason").placeholder = "可修改或直接确认";
      }
    } catch (_err) {
      if (state.pendingReviewOutcome === outcome && state.boardProblem?.id === prob.id) {
        $("review-reason").placeholder = "可手填一句话死因后直接确认";
      }
    }
  }

  async function confirmReviewAttempt() {
    if (!state.boardProblem || !state.pendingReviewOutcome || state.submittingAttempt) return;
    const prob = state.boardProblem;
    const outcome = state.pendingReviewOutcome;
    state.submittingAttempt = true;
    setFeedbackBtnsDisabled(true);
    try {
      const res = await apiFetch("/api/attempts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          problem_id: prob.id,
          node_id: prob.node_id,
          outcome,
          stuck_stage: $("review-stage").value,
          one_line_reason: $("review-reason").value.trim(),
        }),
      });
      updateNavBadge(res.red_count);
      $("review-drawer").classList.add("hidden");
      const label = outcome === "warn" ? "看提示做出" : "仍然卡壳";
      state.pendingReviewOutcome = null;
      showToast(`已写入错点地图（${label}）· 当前 ${res.health.display_pct}`);
    } catch (err) {
      showToast(`写入失败：${err.message}`);
    } finally {
      state.submittingAttempt = false;
      setFeedbackBtnsDisabled(false);
    }
  }

  // =====================================================
  // 对话渲染与发送
  // =====================================================
  function renderChat() {
    const hasMsgs = state.messages.length > 0;
    $("welcome-wrap").classList.toggle("hidden", hasMsgs);
    const stream = $("chat-stream");
    stream.classList.toggle("hidden", !hasMsgs);
    if (!hasMsgs) return;

    stream.innerHTML = "";
    state.messages.forEach((m) => {
      const row = document.createElement("div");
      row.className = `msg-row ${m.role === "user" ? "is-user" : "is-ai"}`;

      if (m.role === "user") {
        const bubble = document.createElement("div");
        bubble.className = "msg-bubble-user";
        if (m.imageUrl) {
          const img = document.createElement("img");
          img.src = m.imageUrl;
          img.alt = "上传图片";
          bubble.appendChild(img);
        }
        const span = document.createElement("span");
        span.textContent = m.text || "";
        bubble.appendChild(span);
        row.appendChild(bubble);
      } else {
        const turn = document.createElement("div");
        turn.className = "ai-turn";
        const avatar = document.createElement("span");
        avatar.className = "ai-avatar";
        avatar.setAttribute("aria-hidden", "true");
        avatar.textContent = "∫";

        const content = document.createElement("div");
        content.className = "ai-content";

        if (m.metaTag) {
          const tag = document.createElement("span");
          tag.className = `ai-meta-tag ${m.isEscape ? "is-escape" : ""}`;
          tag.textContent = m.metaTag;
          content.appendChild(tag);
        }

        if (m.loading) {
          const dots = document.createElement("div");
          dots.className = "typing-dots";
          dots.innerHTML = `<span class="dot"></span><span class="dot"></span><span class="dot"></span><span>思考中...</span>`;
          content.appendChild(dots);
        } else {
          const textDiv = document.createElement("div");
          textDiv.className = "ai-text";
          setRichMathContent(textDiv, m.text || "");
          content.appendChild(textDiv);
        }

        if (m.boardProblem && m.boardProblem.id) {
          const alreadyListed = (m.problems || []).some((p) => p.id === m.boardProblem.id);
          if (!alreadyListed) {
            const bp = m.boardProblem;
            const bCard = document.createElement("div");
            bCard.className = "board-link-card";
            const info = document.createElement("div");
            info.className = "board-link-info";
            const meta = document.createElement("div");
            meta.className = "board-link-meta";
            meta.innerHTML = `<span class="board-dot" aria-hidden="true"></span><span>交互式板书 · ${escapeHtml(bp.source || bp.id)}</span>`;
            const stemPrev = document.createElement("div");
            stemPrev.className = "board-link-stem";
            setRichMathContent(stemPrev, bp.stem_md || "");
            info.appendChild(meta);
            if (bp.stem_md) info.appendChild(stemPrev);

            const openBtn = document.createElement("button");
            openBtn.type = "button";
            openBtn.className = "btn-open-board";
            openBtn.textContent = "打开交互式板书";
            openBtn.addEventListener("click", () => requestBoardForProblem(bp.id));

            bCard.appendChild(info);
            bCard.appendChild(openBtn);
            content.appendChild(bCard);
          }
        }

        if (m.problems && m.problems.length > 0) {
          const list = document.createElement("div");
          list.className = "gen-prob-list";
          m.problems.forEach((p) => {
            const card = document.createElement("article");
            card.className = "gen-prob-card";

            const head = document.createElement("div");
            head.className = "gen-prob-head";
            head.innerHTML = `<span class="gen-prob-label">${escapeHtml(p.blind_mode ? "混编练习题" : p.source)}</span>`;
            if (p.is_isomorphic) {
              const iso = document.createElement("span");
              iso.className = "iso-badge";
              iso.textContent = "AI 同构微调";
              head.appendChild(iso);
            }

            const stem = document.createElement("div");
            stem.className = "gen-prob-stem";
            const pStemText = String(p.stem_md || "").trim();
            const pHasText = pStemText.length >= 6 && !pStemText.includes("请查看题目截图");
            setRichMathContent(stem, pStemText);
            if (p.stem_image && !pHasText) {
              const img = document.createElement("img");
              img.src = `/data/images/${encodeAssetPath(p.stem_image)}`;
              img.alt = "题目截图";
              stem.appendChild(img);
            }

            const foot = document.createElement("div");
            foot.className = "gen-prob-foot";
            const tagsDiv = document.createElement("div");
            tagsDiv.className = "gen-prob-tags";
            if (p.blind_mode) {
              tagsDiv.innerHTML = `<span class="soft-tag">无标签模式</span>`;
            } else {
              (p.prereq_tags || []).forEach((t) => {
                const tg = document.createElement("span");
                tg.className = "soft-tag";
                tg.textContent = t;
                tagsDiv.appendChild(tg);
              });
            }

            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "btn-open-board";
            btn.textContent = "卡壳了 · 为此题生成板书";
            btn.addEventListener("click", () => requestBoardForProblem(p.id));

            foot.appendChild(tagsDiv);
            foot.appendChild(btn);

            card.appendChild(head);
            card.appendChild(stem);
            card.appendChild(foot);
            list.appendChild(card);
          });
          content.appendChild(list);
        }

        if (m.pdfExports && m.pdfExports.length > 0) {
          const isDesktop =
            Boolean(window.pywebview) ||
            Boolean(window.__YSC_DESKTOP__) ||
            navigator.userAgent.includes("YaoshuDesktop");
          const pdfList = document.createElement("div");
          pdfList.className = "pdf-card-list";
          m.pdfExports.forEach((pdf) => {
            const tags = [pdf.style_label || "练习卷", `共 ${pdf.problem_count} 题`, `${pdf.size_kb} KB`];
            if (pdf.include_answers) tags.push("含独立答案页");
            if (pdf.include_notes) tags.push("含二级结论");
            if (pdf.blind_mode) tags.push("无标签盲测");
            const card = document.createElement("div");
            card.className = "pdf-export-card";
            card.innerHTML = `
              <div class="pdf-card-left">
                <span class="pdf-icon-box" aria-hidden="true">
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                    <polyline points="14 2 14 8 20 8"></polyline>
                    <line x1="8" y1="13" x2="16" y2="13"></line>
                    <line x1="8" y1="17" x2="13" y2="17"></line>
                  </svg>
                </span>
                <div class="pdf-card-info">
                  <span class="pdf-card-title">${escapeHtml(pdf.title || pdf.filename)}</span>
                  <span class="pdf-card-meta">${escapeHtml(tags.join(" · "))}</span>
                </div>
              </div>
              <div class="pdf-card-actions">
                <a class="btn-pdf-action" data-pdf-action="open" href="${escapeHtml(pdf.preview_url)}" target="_blank" rel="noopener">预览 / 打印</a>
                <a class="btn-pdf-action primary" data-pdf-action="reveal" href="${escapeHtml(pdf.download_url)}" download>${isDesktop ? "打开位置" : "下载 PDF"}</a>
              </div>
            `;
            const openBtn = card.querySelector('[data-pdf-action="open"]');
            const revealBtn = card.querySelector('[data-pdf-action="reveal"]');
            if (openBtn) {
              openBtn.addEventListener("click", async (ev) => {
                if (!(Boolean(window.pywebview) || Boolean(window.__YSC_DESKTOP__) || navigator.userAgent.includes("YaoshuDesktop"))) {
                  return;
                }
                ev.preventDefault();
                try {
                  await apiFetch(`/api/exports/${encodeURIComponent(pdf.filename)}/open`, { method: "POST" });
                  showToast("已在系统默认阅读器中打开 PDF");
                } catch (err) {
                  showToast(`打开 PDF 失败：${err.message}`);
                }
              });
            }
            if (revealBtn) {
              revealBtn.addEventListener("click", async (ev) => {
                if (!(Boolean(window.pywebview) || Boolean(window.__YSC_DESKTOP__) || navigator.userAgent.includes("YaoshuDesktop"))) {
                  return;
                }
                ev.preventDefault();
                try {
                  await apiFetch(`/api/exports/${encodeURIComponent(pdf.filename)}/reveal`, { method: "POST" });
                  showToast("已在文件夹中定位 PDF");
                } catch (err) {
                  showToast(`定位 PDF 失败：${err.message}`);
                }
              });
            }
            pdfList.appendChild(card);
          });
          content.appendChild(pdfList);
        }

        turn.appendChild(avatar);
        turn.appendChild(content);
        row.appendChild(turn);
      }

      stream.appendChild(row);
    });

    const scroller = $("chat-scroll");
    scroller.scrollTop = scroller.scrollHeight;
  }

  function renderUploadPreview() {
    const bar = $("upload-preview-bar");
    const up = state.pendingUpload;
    if (!up) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    $("upload-preview-img").src = up.url;
    $("upload-filename").textContent = up.filename || "已附加图片";
    document.querySelectorAll(".intent-pill").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.intent === up.intent);
    });
  }

  async function uploadImageFile(file) {
    const formData = new FormData();
    formData.append("file", file);
    showToast("正在上传图片...");
    try {
      const res = await apiFetch("/api/upload", { method: "POST", body: formData });
      state.pendingUpload = {
        imagePath: res.image_path,
        url: res.url,
        filename: res.filename || file.name,
        // 未开板书时默认判断为草稿或原题可切换
        intent: "sketch",
      };
      renderUploadPreview();
      showToast("图片已就绪，点击发送即可识别");
    } catch (err) {
      showToast(`上传失败：${err.message}`);
    }
  }

  async function sendMessage(rawText, opts = {}) {
    if (state.sending) return;
    const text = (rawText || "").trim();
    const upload = state.pendingUpload;
    if (!text && !upload) return;

    state.sending = true;
    $("btn-send").disabled = true;

    const userMsg = {
      role: "user",
      text: text || (upload?.intent === "problem" ? "帮我识别这道题并生成交互式板书" : "帮我看看这张手写草稿纸错在哪一行"),
      imageUrl: upload?.url || null,
    };
    state.messages.push(userMsg);

    const targetSessionId = state.sessionId;
    const payload = {
      session_id: targetSessionId,
      message: userMsg.text,
      image_path: upload?.imagePath || null,
      image_intent: upload?.intent || "auto",
      active_problem_id: state.boardProblem ? state.boardProblem.id : null,
      active_step_id: state.boardProblem ? state.activeStepId : null,
      recent_problem_ids: state.recentProblemIds,
      blind_mode: Boolean(opts.blindMode),
    };

    state.pendingUpload = null;
    renderUploadPreview();

    const loadingMsg = { role: "ai", loading: true };
    state.messages.push(loadingMsg);
    renderChat();

    try {
      const res = await apiFetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (res.settings_updated) {
        fillSettingsForm(res.settings_updated);
        cacheSettingsSafely(res.settings_updated);
      }

      if (res.recorded_attempts && res.recorded_attempts.length > 0) {
        const lastRec = res.recorded_attempts[res.recorded_attempts.length - 1];
        if (typeof lastRec.red_count === "number") updateNavBadge(lastRec.red_count);
        else refreshRedBadgeSilent();
        if (state.activeView === "map") loadAndRenderMap();
      } else if (res.map_changed) {
        if (typeof res.red_count === "number") updateNavBadge(res.red_count);
        else refreshRedBadgeSilent();
        if (state.activeView === "map") loadAndRenderMap();
      } else if (res.suggested_review && res.suggested_review.health) {
        refreshRedBadgeSilent();
      }

      if (res.sessions_changed) {
        refreshSessionList();
      }

      // 若请求期间用户已切换到其他会话/新建对话，绝不将旧会话回复串台写入当前视图
      if (state.sessionId !== targetSessionId) {
        refreshSessionList();
        showToast("原对话已生成回复，可在左侧历史对话查看");
        return;
      }

      // 替换思考占位消息
      const idx = state.messages.indexOf(loadingMsg);
      const aiMsg = {
        role: "ai",
        metaTag: res.meta_tag || "",
        isEscape: Boolean(res.is_escape),
        text: res.reply || "",
        problems: res.problems || [],
        boardProblem: res.board_problem || null,
        pdfExports: res.pdf_exports || [],
      };
      (res.problems || []).forEach((p) => rememberProblemId(p.id));
      if (res.board_problem?.id) rememberProblemId(res.board_problem.id);
      if (idx >= 0) state.messages[idx] = aiMsg;
      else state.messages.push(aiMsg);

      if (res.board_problem && res.board_skeleton) {
        openBoardWithData(res.board_problem, res.board_skeleton, res.matched_notes || []);
      }

      // 执行 Agent 下发的实时界面操控指令
      if (Array.isArray(res.ui_actions)) {
        res.ui_actions.forEach((act) => {
          if (!act || !act.action) return;
          if (act.action === "switch_view" && act.view) {
            switchView(act.view);
          } else if (act.action === "close_board") {
            closeBoard({ clearLast: false });
          } else if (act.action === "set_board_ratio" && typeof act.ratio === "number") {
            applyBoardWidthRatio(act.ratio);
            writeLocal(STORAGE_KEYS.boardRatio, Number(act.ratio).toFixed(4));
          } else if (act.action === "open_settings") {
            openSettingsModal();
          } else if (act.action === "open_import") {
            openImportModal(act.import_kind === "problemset" ? "problemset" : "textbook");
          } else if (act.action === "toggle_hint") {
            if (state.boardProblem) toggleHint();
          } else if (act.action === "toggle_official") {
            if (state.boardProblem) toggleOfficial();
          } else if (act.action === "focus_step" && act.step_id) {
            if (state.boardProblem) {
              state.activeStepId = act.step_id;
              syncActiveStepCards();
              renderAnchorChip();
            }
          } else if (act.action === "close_modals") {
            document.querySelectorAll(".modal-backdrop").forEach((bd) => closeModal(bd));
          }
        });
      }

      if (res.recorded_attempts && res.recorded_attempts.length > 0) {
        const lastRec = res.recorded_attempts[res.recorded_attempts.length - 1];
        if (lastRec.intercepted_careless) {
          showToast("已拦截纯粗心/笔误：不入错点地图，不扣健康分");
        } else {
          showToast(`已写入错点地图 · 当前 ${lastRec.health.display_pct}（${lastRec.health.status_text}）`);
        }
      } else if (res.settings_updated) {
        showToast("AI 已更新软件设置并立即生效");
      } else if (res.map_changed) {
        showToast("错点地图数据已同步更新");
      }
      writeLocal(STORAGE_KEYS.activeSession, state.sessionId);
      renderChat();
      refreshSessionList();
    } catch (err) {
      if (state.sessionId !== targetSessionId) {
        showToast(`原对话请求失败：${err.message}`);
        return;
      }
      const idx = state.messages.indexOf(loadingMsg);
      const errMsg = {
        role: "ai",
        metaTag: "请求异常",
        isEscape: true,
        text: `调用本地模型或后端失败：${err.message}\n请确认本地 Magpie 或自定义模型 API 服务正在运行。`,
      };
      if (idx >= 0) state.messages[idx] = errMsg;
      else state.messages.push(errMsg);
      renderChat();
    } finally {
      state.sending = false;
      $("btn-send").disabled = false;
    }
  }

  // =====================================================
  // 视图 2：错点地图
  // =====================================================
  async function refreshRedBadgeSilent() {
    try {
      const data = await apiFetch("/api/map");
      updateNavBadge(data.red_count);
    } catch (_e) {
      // ignore
    }
  }

  async function loadAndRenderMap() {
    try {
      const data = await apiFetch("/api/map");
      state.mapData = data;
      updateNavBadge(data.red_count);
      if (!state.selectedNodeId && data.nodes && data.nodes.length > 0) {
        const firstRed = data.nodes.find((n) => n.health.bucket === "red");
        state.selectedNodeId = (firstRed || data.nodes[0]).id;
      }
      renderMapView();
    } catch (err) {
      $("map-canvas").innerHTML = `<div class="map-empty">加载错点地图失败：${escapeHtml(err.message)}</div>`;
    }
  }

  function renderMapView() {
    const data = state.mapData;
    if (!data) return;

    const c = data.counts || { red: 0, amber: 0, green: 0, cold: 0 };
    $("map-summary").textContent = `急诊 ${c.red} · 扫雷 ${c.amber} · 已打通 ${c.green} · 未满3题 ${c.cold}（仅统计最近 5 次有效实战）`;

    document.querySelectorAll("#map-filters .filter-pill").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.filter === state.mapFilter);
    });

    const canvas = $("map-canvas");
    canvas.innerHTML = "";
    const visibleNodes = [];

    (data.chapters || []).forEach((ch) => {
      const chNodes = (ch.nodes || []).filter(
        (n) => state.mapFilter === "all" || n.health.bucket === state.mapFilter
      );
      if (chNodes.length === 0) return;
      visibleNodes.push(...chNodes);

      const zone = document.createElement("div");
      zone.className = "chapter-zone";
      zone.innerHTML = `
        <div class="chapter-head">
          <div class="chapter-badge">
            <span class="chapter-num">${escapeHtml(ch.num)}</span>
            <span>${escapeHtml(ch.name)}</span>
          </div>
          <span class="chapter-meta">${chNodes.length} 个题型节点</span>
        </div>
      `;
      const grid = document.createElement("div");
      grid.className = "chapter-nodes";

      chNodes.forEach((node) => {
        const h = node.health;
        const selected = node.id === state.selectedNodeId;
        const stats =
          h.bucket === "cold"
            ? `已采样 ${h.recent.length} 次 · 差 ${3 - h.recent.length} 题亮灯`
            : `近${h.recent.length}题: ${h.ok_count}对 · ${h.warn_count}超时 · ${h.bad_count}卡壳`;
        const stockText =
          node.blocked_by_tags && node.blocked_by_tags.length > 0 && node.unseen_eligible_count === 0
            ? `待解锁：${node.blocked_by_tags[0]}`
            : node.needs_isomorphic
            ? `余量仅 ${node.unseen_eligible_count} 道 · 自动补同构题`
            : `未做合规原题 ${node.unseen_eligible_count} 道`;

        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `map-node status-${h.bucket} ${selected ? "is-selected" : ""}`;
        btn.innerHTML = `
          <div class="node-top">
            <div class="node-title-col">
              <span class="node-title">${escapeHtml(node.name)}</span>
              <div class="node-tags">
                <span class="mini-tag ${node.is_cross ? "mini-tag-cross" : ""}">${escapeHtml(node.chapter_label)}</span>
                <span class="mini-tag">${escapeHtml(h.stuck_stage)}</span>
              </div>
            </div>
            <span class="status-pill ${h.bucket}">${escapeHtml(h.status_text)}</span>
          </div>
          <div class="health-row">
            <span class="health-pct ${h.bucket} num">${escapeHtml(h.display_pct)}</span>
            <span class="health-counts">${escapeHtml(stats)}</span>
          </div>
          <div class="health-bar-track">
            <div class="health-bar-fill ${h.bucket}" style="width: ${h.bar_pct}%"></div>
          </div>
          <div class="node-foot-line">
            <span class="${node.needs_isomorphic ? "node-stock-warn" : ""}">${escapeHtml(stockText)}</span>
            <span>查看详情 ›</span>
          </div>
        `;
        btn.addEventListener("click", () => {
          state.selectedNodeId = node.id;
          renderMapView();
        });
        grid.appendChild(btn);
      });

      zone.appendChild(grid);
      canvas.appendChild(zone);
    });

    if (visibleNodes.length === 0) {
      if (!data.nodes || data.nodes.length === 0) {
        canvas.innerHTML = `<div class="map-empty">错点地图已清空。<br/>后续你在对话里讲题、做题或让 AI 记录错题时，对应知识点节点会自动在这里生长并追踪近 5 次健康度。</div>`;
      } else {
        canvas.innerHTML = `<div class="map-empty">该状态下暂无题型节点。</div>`;
      }
    }

    renderMapDetail(visibleNodes);
  }

  function renderMapDetail(visibleNodes = null) {
    const data = state.mapData;
    const panel = $("map-detail");
    if (!data) return;

    const pool = Array.isArray(visibleNodes)
      ? visibleNodes
      : (data.chapters || []).flatMap((ch) => ch.nodes || []);
    let selected = pool.find((n) => n.id === state.selectedNodeId) || pool[0] || null;
    if (selected && selected.id !== state.selectedNodeId) {
      state.selectedNodeId = selected.id;
    }
    if (!selected) {
      panel.innerHTML =
        !data.nodes || data.nodes.length === 0
          ? `<div class="map-empty">暂无可诊断节点。<br/>在「AI 对话」中记录第一道错题或练习结果后，这里会实时显示轨迹、高频死因与关联二级结论。</div>`
          : `<div class="map-empty">当前筛选状态下暂无节点，请切换上方状态筛选或选择「全部」。</div>`;
      return;
    }

    const h = selected.health;
    const labelMap = { ok: "独立对", warn: "超时/提示", bad: "卡壳" };
    const pillsHtml = [];
    for (let i = 0; i < 5; i += 1) {
      const r = h.recent[i];
      pillsHtml.push(
        r
          ? `<span class="traj-pill ${r}">#${i + 1} ${labelMap[r] || r}</span>`
          : `<span class="traj-pill empty">#${i + 1} 暂无</span>`
      );
    }

    panel.innerHTML = `
      <div class="detail-head">
        <div class="detail-top-row">
          <span class="mini-tag ${selected.is_cross ? "mini-tag-cross" : ""}">${escapeHtml(selected.chapter_label)}</span>
          <span class="status-pill ${h.bucket}">${escapeHtml(h.status_text)}</span>
        </div>
        <h2 class="detail-title">${escapeHtml(selected.name)}</h2>
      </div>

      <div class="detail-gauge">
        <span class="gauge-num ${h.bucket} num">${escapeHtml(h.display_pct)}</span>
        <div class="gauge-right">
          <div class="health-bar-track">
            <div class="health-bar-fill ${h.bucket}" style="width: ${h.bar_pct}%"></div>
          </div>
          <span class="gauge-desc">${escapeHtml(h.summary)}</span>
        </div>
      </div>

      <div class="detail-block">
        <span class="detail-label">最近 5 次实战轨迹</span>
        <div class="trajectory-row">${pillsHtml.join("")}</div>
      </div>

      <div class="detail-block">
        <span class="detail-label">高频一句话死因</span>
        <div class="cause-box ${h.bucket}" id="detail-cause-box">${mdToSafeHtml(h.death_cause)}</div>
      </div>

      <div class="detail-block" id="detail-notes-wrap">
        <span class="detail-label">关联静态《课堂二级结论》</span>
      </div>

      <div class="detail-cta-wrap">
        <button type="button" class="btn-ask-ai" id="btn-map-ask-ai">让 AI 针对此错点出题</button>
        <span class="cta-sub">${
          selected.needs_isomorphic
            ? `原题余量仅 ${selected.unseen_eligible_count} 道，将在对话中自动补 AI 同构微调题`
            : "将在 AI 对话窗中直接发起定向练习"
        }</span>
      </div>
    `;

    const notesWrap = $("detail-notes-wrap");
    (selected.notes || []).forEach((n) => {
      const card = document.createElement("div");
      card.className = "detail-note-card";
      card.innerHTML = `
        <div class="detail-note-title">《${escapeHtml(n.title)}》</div>
        <div class="note-kv"><span class="note-k">触发特征</span><span class="note-v">${mdToSafeHtml(n.trigger)}</span></div>
        <div class="note-kv"><span class="note-k">核心公式</span><span class="note-v">${mdToSafeHtml(n.formula)}</span></div>
        <div class="note-kv"><span class="note-k">典型反例</span><span class="note-v note-v-warn">${mdToSafeHtml(n.counter)}</span></div>
      `;
      notesWrap.appendChild(card);
    });
    if (!selected.notes || selected.notes.length === 0) {
      const empty = document.createElement("div");
      empty.className = "muted-small";
      empty.textContent = "该节点暂未关联静态二级结论笔记。";
      notesWrap.appendChild(empty);
    }
    renderMathIn($("detail-cause-box"));
    renderMathIn(notesWrap);

    $("btn-map-ask-ai").addEventListener("click", () => {
      switchView("chat");
      sendMessage(`请针对题型「${selected.name}」（node_id=${selected.id}），严格按白名单给我出 2 道练习题`);
    });
  }

  async function openNoteModal(noteId) {
    try {
      const n = await apiFetch(`/api/notes/${encodeURIComponent(noteId)}`);
      $("modal-note-title").textContent = `《${n.title}》`;
      const body = $("modal-note-body");
      body.innerHTML = `
        <div class="note-kv"><span class="note-k">所属章节</span><span class="note-v">${escapeHtml(n.chapter)}</span></div>
        <div class="note-kv"><span class="note-k">触发特征</span><span class="note-v">${mdToSafeHtml(n.trigger)}</span></div>
        <div class="note-kv"><span class="note-k">核心公式</span><span class="note-v">${mdToSafeHtml(n.formula)}</span></div>
        <div class="note-kv"><span class="note-k">典型反例</span><span class="note-v note-v-warn">${mdToSafeHtml(n.counter)}</span></div>
      `;
      renderMathIn(body);
      openModal("modal-note");
    } catch (err) {
      showToast(`读取二级结论失败：${err.message}`);
    }
  }

  // =====================================================
  // 历史对话列表与恢复（刷新页面不丢失）
  // =====================================================
  function renderSessionList() {
    const listEl = $("session-list");
    if (!listEl) return;
    listEl.innerHTML = "";
    if (!state.sessions || state.sessions.length === 0) {
      listEl.innerHTML = `<div class="session-empty">暂无历史对话</div>`;
      return;
    }
    state.sessions.forEach((s) => {
      const isActive = state.activeView === "chat" && s.id === state.sessionId;
      const item = document.createElement("div");
      item.className = `session-item ${isActive ? "is-active" : ""}`;
      item.innerHTML = `
        <button type="button" class="session-title" title="${escapeHtml(s.title)}">${escapeHtml(s.title || "新对话")}</button>
        <button type="button" class="session-del" title="删除此对话" aria-label="删除此对话">×</button>
      `;
      item.addEventListener("click", (e) => {
        if (e.target.closest(".session-del")) return;
        switchView("chat");
        loadSessionById(s.id);
      });
      item.querySelector(".session-del").addEventListener("click", async (e) => {
        e.stopPropagation();
        item.classList.add("is-removing");
        try {
          await apiFetch(`/api/sessions/${encodeURIComponent(s.id)}`, { method: "DELETE" });
          await new Promise((r) => setTimeout(r, 210));
          if (state.sessionId === s.id) {
            state.sessionId = genSessionId();
            state.messages = [];
            state.recentProblemIds = [];
            writeLocal(STORAGE_KEYS.activeSession, NEW_CHAT_SENTINEL);
            closeBoard({ clearLast: true });
            renderChat();
          }
          await refreshSessionList();
          showToast("已删除该对话");
        } catch (err) {
          item.classList.remove("is-removing");
          showToast(`删除失败：${err.message}`);
        }
      });
      listEl.appendChild(item);
    });
  }

  async function refreshSessionList() {
    try {
      const data = await apiFetch("/api/sessions");
      state.sessions = data.sessions || [];
      renderSessionList();
      return state.sessions;
    } catch (_e) {
      return state.sessions;
    }
  }

  async function loadSessionById(sessionId) {
    const reqSeq = ++sessionLoadSeq;
    try {
      const data = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (reqSeq !== sessionLoadSeq) return;
      state.sessionId = data.session.id;
      writeLocal(STORAGE_KEYS.activeSession, state.sessionId);
      state.messages = (data.messages || []).map((m) => ({
        role: m.role === "assistant" ? "ai" : "user",
        text: m.content || "",
        imageUrl: m.image_url || null,
        metaTag: m.meta_tag || "",
        isEscape: Boolean(m.is_escape),
        problems: m.problems || [],
        boardProblem: m.board_problem || null,
        pdfExports: m.pdf_exports || [],
      }));
      state.recentProblemIds = [];
      let latestBoardProb = data.session.active_problem || null;
      state.messages.forEach((m) => {
        (m.problems || []).forEach((p) => rememberProblemId(p.id));
        if (m.boardProblem?.id) {
          rememberProblemId(m.boardProblem.id);
          latestBoardProb = m.boardProblem;
        }
      });
      if (data.session.active_problem_id) {
        rememberProblemId(data.session.active_problem_id);
      }
      closeBoard({ clearLast: true });
      if (latestBoardProb && latestBoardProb.id) {
        state.lastBoardProblem = {
          id: latestBoardProb.id,
          source: latestBoardProb.source || "",
          node_id: latestBoardProb.node_id || "",
          stem_md: latestBoardProb.stem_md || "",
          is_isomorphic: Boolean(latestBoardProb.is_isomorphic),
        };
      }
      renderBoardReopenBar();
      renderChat();
      renderSessionList();
    } catch (err) {
      if (reqSeq === sessionLoadSeq) {
        showToast(`加载历史对话失败：${err.message}`);
      }
    }
  }

  // =====================================================
  // 设置中心（API / 前置性格提示词 / 深色模式）
  // =====================================================
  function applyTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    state.theme = t;
    if (t === "dark") document.documentElement.setAttribute("data-theme", "dark");
    else document.documentElement.removeAttribute("data-theme");
    writeLocal(STORAGE_KEYS.theme, t);
    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.themeChoice === t);
    });
  }

  function applyReasoningEffortUI(effort) {
    let idx = REASONING_LEVELS.findIndex((lv) => lv.value === effort);
    if (idx < 0) idx = 2; // default medium
    const lv = REASONING_LEVELS[idx];
    state.reasoningEffort = lv.value;
    const slider = $("cfg-reasoning-effort");
    if (slider) slider.value = String(idx);
    const fill = $("reasoning-slider-fill");
    if (fill) fill.style.width = `${(idx / (REASONING_LEVELS.length - 1)) * 100}%`;
    const badge = $("reasoning-badge");
    if (badge) badge.textContent = lv.badge;
    const desc = $("reasoning-desc");
    if (desc) desc.textContent = lv.desc;
    document.querySelectorAll(".codex-stop").forEach((dot) => {
      const di = Number(dot.dataset.idx);
      dot.classList.toggle("is-passed", di < idx);
      dot.classList.toggle("is-current", di === idx);
    });
    document.querySelectorAll(".codex-label-btn").forEach((btn) => {
      btn.classList.toggle("is-active", Number(btn.dataset.effortIdx) === idx);
    });
  }

  function fillSettingsForm(cfg) {
    if (!cfg) return;
    if (typeof cfg.llm_base_url === "string") $("cfg-base-url").value = cfg.llm_base_url;
    if (typeof cfg.llm_api_key === "string") $("cfg-api-key").value = cfg.llm_api_key;
    if (typeof cfg.llm_model === "string") $("cfg-model").value = cfg.llm_model;
    if (typeof cfg.persona_prompt === "string") $("cfg-persona").value = cfg.persona_prompt;
    if (cfg.theme) applyTheme(cfg.theme);
    if (cfg.reasoning_effort) applyReasoningEffortUI(cfg.reasoning_effort);
  }

  async function loadSettingsIntoUI() {
    // 1. 先从本地缓存立即填充，保证弹窗永远有内容可看
    try {
      const cached = readLocal(STORAGE_KEYS.settings);
      if (cached) fillSettingsForm(JSON.parse(cached));
    } catch (_e) {}

    // 2. 再异步从后端同步最新值
    try {
      const cfg = await apiFetch("/api/settings");
      fillSettingsForm(cfg);
      cacheSettingsSafely(cfg);
    } catch (_err) {
      // 后端短暂不可达时不阻断弹窗显示
    }
  }

  async function fetchAvailableModels(silent = false) {
    const btn = $("btn-fetch-models");
    const statusEl = $("model-list-status");
    const sel = $("cfg-model-select");
    const dl = $("cfg-model-datalist");
    if (btn) btn.disabled = true;
    if (!silent && statusEl) statusEl.textContent = "正在获取可用模型...";
    try {
      const res = await apiFetch("/api/settings/models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          llm_base_url: $("cfg-base-url").value.trim() || undefined,
          llm_api_key: $("cfg-api-key").value.trim() || undefined,
        }),
      });
      const models = res.models || [];
      const currentVal = $("cfg-model").value.trim();
      dl.innerHTML = models.map((m) => `<option value="${escapeHtml(m.id)}"></option>`).join("");
      sel.innerHTML =
        `<option value="">— 选择可用模型（共 ${models.length} 个）—</option>` +
        models
          .map((m) => {
            const label = m.label && m.label !== m.id ? `${m.id}（${m.label}）` : m.id;
            const selected = m.id === currentVal ? "selected" : "";
            return `<option value="${escapeHtml(m.id)}" ${selected}>${escapeHtml(label)}</option>`;
          })
          .join("");
      if (statusEl) statusEl.textContent = `已获取到 ${models.length} 个可用模型`;
    } catch (err) {
      if (!silent && statusEl) statusEl.textContent = `获取失败：${err.message}`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function openSettingsModal() {
    $("api-test-status").textContent = "";
    $("api-test-status").className = "settings-status";
    // 同步立刻打开弹窗并带入场动画
    openModal("modal-settings");
    loadSettingsIntoUI().then(() => fetchAvailableModels(true));
  }

  async function testApiConnection() {
    const statusEl = $("api-test-status");
    const btn = $("btn-test-api");
    btn.disabled = true;
    statusEl.className = "settings-status";
    statusEl.textContent = "正在测试联通性...";
    try {
      const res = await apiFetch("/api/settings/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          llm_base_url: $("cfg-base-url").value.trim(),
          llm_api_key: $("cfg-api-key").value.trim(),
          llm_model: $("cfg-model").value.trim(),
        }),
      });
      statusEl.className = "settings-status ok";
      statusEl.textContent = `联通成功（${res.latency_ms} ms · ${res.reply || "OK"}）`;
    } catch (err) {
      statusEl.className = "settings-status err";
      statusEl.textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  }

  async function saveSettings() {
    const btn = $("btn-save-settings");
    btn.disabled = true;
    try {
      const payload = {
        llm_base_url: $("cfg-base-url").value.trim(),
        llm_api_key: $("cfg-api-key").value.trim(),
        llm_model: $("cfg-model").value.trim(),
        persona_prompt: $("cfg-persona").value.trim(),
        theme: state.theme,
        reasoning_effort: state.reasoningEffort,
      };
      const res = await apiFetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      cacheSettingsSafely(res.settings || payload);
      closeModal("modal-settings");
      showToast("设置已保存并立即生效");
    } catch (err) {
      showToast(`保存失败：${err.message}`);
    } finally {
      btn.disabled = false;
    }
  }

  // =====================================================
  // 教材 / 套题导入弹窗
  // =====================================================
  function openImportModal(kind) {
    importPollSeq += 1;
    state.importKind = kind;
    state.importFile = null;
    $("import-file-input").value = "";
    const resEl = $("import-result");
    resEl.classList.add("hidden");
    resEl.classList.remove("is-error");
    resEl.innerHTML = "";
    $("btn-submit-import").disabled = false;

    if (kind === "textbook") {
      $("modal-import-title").textContent = "导入教材 / 课堂二级结论";
      $("import-desc").textContent = "按 0-RAG 架构保存为静态 Markdown 笔记（data/notes/），答疑、制板书与生成讲义 PDF 时会自动按标签动态注入。";
      $("import-file-input").setAttribute("accept", ".md,.txt,.pdf");
      $("import-file-label").textContent = "点击选择或拖拽教材/笔记文件";
      $("import-file-hint").textContent = "支持 .md / .txt / .pdf（最大 2 GB）";
      $("import-options-textbook").classList.remove("hidden");
      $("import-options-problemset").classList.add("hidden");
    } else {
      $("modal-import-title").textContent = "导入套题 / 习题册";
      $("import-desc").textContent = "作为出题源资料写入本地题库（data/kaoyan.db），支持直接对话抽题、无标签混编小测与导出可打印 A4 PDF。";
      $("import-file-input").setAttribute("accept", ".pdf,.jsonl,.zip");
      $("import-file-label").textContent = "点击选择或拖拽套题/习题册文件";
      $("import-file-hint").textContent = "支持 .pdf / .jsonl / .zip（家教扫描包，最大 2 GB）";
      $("import-options-textbook").classList.add("hidden");
      $("import-options-problemset").classList.remove("hidden");
    }
    openModal("modal-import");
  }

  function formatFileSize(bytes) {
    const n = Number(bytes || 0);
    if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    if (n >= 1024) return `${Math.round(n / 1024)} KB`;
    return `${n} B`;
  }

  function getImportAllowedExts() {
    return state.importKind === "textbook" ? [".md", ".txt", ".pdf"] : [".pdf", ".jsonl", ".zip"];
  }

  function extractDroppedFile(e) {
    const dt = e && e.dataTransfer;
    if (!dt) return null;
    if (dt.files && dt.files.length > 0) return dt.files[0];
    if (dt.items && dt.items.length > 0) {
      for (let i = 0; i < dt.items.length; i += 1) {
        const it = dt.items[i];
        if (it && it.kind === "file") {
          const f = it.getAsFile();
          if (f) return f;
        }
      }
    }
    return null;
  }

  function isFileDragEvent(e) {
    const dt = e && e.dataTransfer;
    if (!dt) return false;
    if (dt.types && Array.from(dt.types).some((t) => String(t).toLowerCase() === "files")) return true;
    if (dt.files && dt.files.length > 0) return true;
    return false;
  }

  function applySelectedImportFile(file) {
    if (!file) {
      state.importFile = null;
      $("import-file-label").textContent =
        state.importKind === "textbook" ? "点击选择或拖拽教材/笔记文件" : "点击选择或拖拽套题/习题册文件";
      return false;
    }
    const name = String(file.name || "");
    const dotIdx = name.lastIndexOf(".");
    const ext = dotIdx >= 0 ? name.slice(dotIdx).toLowerCase() : "";
    const allowed = getImportAllowedExts();
    const resEl = $("import-result");
    if (!allowed.includes(ext)) {
      const msg = `不支持的文件格式：${ext || "未知"}，请使用 ${allowed.join(" / ")}`;
      resEl.classList.remove("hidden");
      resEl.classList.add("is-error");
      resEl.textContent = msg;
      showToast(msg);
      return false;
    }
    state.importFile = file;
    resEl.classList.add("hidden");
    resEl.classList.remove("is-error");
    resEl.innerHTML = "";
    $("import-file-label").textContent = `${name}（${formatFileSize(file.size)}）`;
    showToast(`已选择文件：${name}`);
    return true;
  }

  async function submitImport() {
    if (!state.importFile) {
      showToast("请先选择要导入的文件");
      return;
    }
    const pollSeq = ++importPollSeq;
    const importKind = state.importKind;
    const btn = $("btn-submit-import");
    const resEl = $("import-result");
    btn.disabled = true;
    resEl.classList.remove("hidden", "is-error");
    resEl.textContent = "正在解析并导入，请稍候（开启 AI 提炼/标注可能需要十余秒）...";

    const formData = new FormData();
    formData.append("file", state.importFile);
    formData.append("kind", importKind);
    if (importKind === "textbook") {
      formData.append("auto_extract", String($("opt-auto-extract").checked));
    } else {
      formData.append("pdf_mode", $("opt-pdf-mode").value);
      formData.append("auto_tag", String($("opt-auto-tag").checked));
    }

    const renderImportSuccess = (data) => {
      const rateStr =
        typeof data.success_rate === "number" && data.total_pages
          ? `（共 ${data.total_pages} 页 · 成功率 ${data.success_rate}%${data.workers_used ? ` · ${data.workers_used} 核` : ""}）`
          : "";
      if (importKind === "textbook") {
        const titles = (data.note_titles || []).slice(0, 5).map((t) => `《${t}》`).join("、");
        resEl.innerHTML = `<strong>导入成功！</strong>已注入 <strong>${data.notes_added}</strong> 条二级结论笔记${escapeHtml(rateStr)}（总计 ${data.total_notes_count} 条）。<br/>文件：<code>${escapeHtml(data.saved_file)}</code>${titles ? `<br/>示例：${escapeHtml(titles)}` : ""}`;
        showToast(`教材二级结论已注入（+${data.notes_added} 条）`);
      } else {
        const warnHtml = data.warning ? `<br/><span class="muted-small">提示：${escapeHtml(data.warning)}</span>` : "";
        resEl.innerHTML = `<strong>导入成功！</strong>已入库 <strong>${data.problems_imported}</strong> 道题目/解析${escapeHtml(rateStr)}至本地题库。<br/>文件：<code>${escapeHtml(data.saved_file)}</code>${warnHtml}`;
        showToast(`套题已入库（+${data.problems_imported} 条）`);
      }
      refreshRedBadgeSilent();
      if (state.activeView === "map") {
        loadAndRenderMap();
      }
    };

    try {
      const job = await apiFetch("/api/import/jobs", { method: "POST", body: formData });
      if (pollSeq !== importPollSeq) return;
      const jobId = job.job_id;
      let transientErrors = 0;
      while (pollSeq === importPollSeq) {
        await new Promise((resolve) => setTimeout(resolve, 900));
        if (pollSeq !== importPollSeq) return;
        let status;
        try {
          status = await apiFetch(`/api/import/jobs/${encodeURIComponent(jobId)}`);
          transientErrors = 0;
        } catch (pollErr) {
          transientErrors += 1;
          if (transientErrors >= 3) throw pollErr;
          continue;
        }
        if (pollSeq !== importPollSeq) return;
        const p = status.progress || {};
        if (status.status === "running") {
          const etaText = p.eta_s > 0 ? ` · 预计剩余 ${Math.round(p.eta_s)}s` : "";
          resEl.textContent = p.message ? `${p.message}${etaText}` : "正在后台多核处理，请稍候...";
          continue;
        }
        if (status.status === "error") {
          throw new Error(status.error || "后台导入失败");
        }
        renderImportSuccess(status.result || {});
        break;
      }
    } catch (err) {
      if (pollSeq !== importPollSeq) return;
      resEl.classList.add("is-error");
      resEl.textContent = `导入失败：${err.message}`;
    } finally {
      if (pollSeq === importPollSeq) {
        btn.disabled = false;
      }
    }
  }

  // =====================================================
  // 事件绑定
  // =====================================================
  function bindSplitResizer() {
    const resizer = $("board-resizer");
    const layout = $("chat-layout");
    if (!resizer || !layout) return;

    let dragging = false;
    const onPointerMove = (e) => {
      if (!dragging) return;
      const rect = layout.getBoundingClientRect();
      if (rect.width <= 0) return;
      const resizerW = resizer.getBoundingClientRect().width || 10;
      const minPx = 320;
      const maxPx = Math.max(minPx, rect.width - resizerW - minPx);
      const rawLeft = e.clientX - rect.left;
      const clampedLeft = Math.min(maxPx, Math.max(minPx, rawLeft));
      const ratio = clampedLeft / rect.width;
      applyBoardWidthRatio(ratio);
    };

    const stopDrag = (e) => {
      if (!dragging) return;
      dragging = false;
      layout.classList.remove("is-resizing");
      try {
        if (e && e.pointerId !== undefined) resizer.releasePointerCapture(e.pointerId);
      } catch (_err) {}
      const boardW = parseFloat(layout.style.getPropertyValue("--board-w")) / 100;
      if (Number.isFinite(boardW)) {
        writeLocal(STORAGE_KEYS.boardRatio, boardW.toFixed(4));
      }
    };

    resizer.addEventListener("pointerdown", (e) => {
      if (!layout.classList.contains("has-board")) return;
      dragging = true;
      layout.classList.add("is-resizing");
      resizer.setPointerCapture(e.pointerId);
      onPointerMove(e);
    });
    resizer.addEventListener("pointermove", onPointerMove);
    resizer.addEventListener("pointerup", stopDrag);
    resizer.addEventListener("pointercancel", stopDrag);
    resizer.addEventListener("dblclick", () => {
      applyBoardWidthRatio(0.48);
      writeLocal(STORAGE_KEYS.boardRatio, "0.48");
    });
  }

  function bindEvents() {
    bindSplitResizer();
    document.querySelectorAll(".side-item[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    $("btn-open-settings").addEventListener("click", openSettingsModal);
    $("btn-test-api").addEventListener("click", testApiConnection);
    $("btn-fetch-models").addEventListener("click", () => fetchAvailableModels(false));
    $("cfg-model-select").addEventListener("change", (e) => {
      if (e.target.value) $("cfg-model").value = e.target.value;
    });
    const settingsForm = $("settings-form");
    if (settingsForm) {
      settingsForm.addEventListener("submit", (e) => {
        e.preventDefault();
        saveSettings();
      });
    } else {
      $("btn-save-settings").addEventListener("click", saveSettings);
    }
    $("btn-toggle-key-vis").addEventListener("click", () => {
      const inp = $("cfg-api-key");
      const show = inp.type === "password";
      inp.type = show ? "text" : "password";
      $("btn-toggle-key-vis").textContent = show ? "隐藏" : "显示";
    });
    document.querySelectorAll("[data-theme-choice]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const chosen = btn.dataset.themeChoice;
        applyTheme(chosen);
        try {
          const cached = JSON.parse(readLocal(STORAGE_KEYS.settings) || "{}");
          cached.theme = chosen;
          cacheSettingsSafely(cached);
        } catch (_e) {}
        apiFetch("/api/settings", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ theme: chosen }),
        }).catch(() => {});
      });
    });

    const reasoningSlider = $("cfg-reasoning-effort");
    if (reasoningSlider) {
      const onEffortIdx = (rawIdx) => {
        const idx = Math.max(0, Math.min(REASONING_LEVELS.length - 1, Number(rawIdx) || 0));
        applyReasoningEffortUI(REASONING_LEVELS[idx].value);
      };
      reasoningSlider.addEventListener("input", (e) => onEffortIdx(e.target.value));
      reasoningSlider.addEventListener("change", (e) => onEffortIdx(e.target.value));
      document.querySelectorAll(".codex-label-btn").forEach((btn) => {
        btn.addEventListener("click", () => onEffortIdx(btn.dataset.effortIdx));
      });
    }

    $("btn-open-import-textbook").addEventListener("click", () => openImportModal("textbook"));
    $("btn-open-import-problemset").addEventListener("click", () => openImportModal("problemset"));
    $("import-file-input").addEventListener("change", (e) => {
      const f = e.target.files && e.target.files[0];
      applySelectedImportFile(f || null);
    });
    const importModal = $("modal-import");
    const dropzone = $("import-dropzone");
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        $("import-file-input").click();
      }
    });

    // 全局阻止浏览器/WebView2 误打开拖入的本地文件导致整页跳转
    window.addEventListener("dragover", (e) => {
      if (isFileDragEvent(e)) {
        e.preventDefault();
        if (e.dataTransfer) {
          e.dataTransfer.dropEffect =
            importModal && !importModal.classList.contains("hidden") ? "copy" : "none";
        }
      }
    });
    window.addEventListener("drop", (e) => {
      if (isFileDragEvent(e)) {
        e.preventDefault();
        modalDragDepth = 0;
        dropzone.classList.remove("is-dragover");
      }
    });
    window.addEventListener("dragend", () => {
      modalDragDepth = 0;
      dropzone.classList.remove("is-dragover");
    });

    // 在导入弹窗内任意位置拖放均可识别并高亮虚线框，杜绝子元素 dragleave 闪烁
    let modalDragDepth = 0;
    importModal.addEventListener("dragenter", (e) => {
      if (!isFileDragEvent(e)) return;
      e.preventDefault();
      e.stopPropagation();
      modalDragDepth += 1;
      dropzone.classList.add("is-dragover");
      if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    });
    importModal.addEventListener("dragover", (e) => {
      if (!isFileDragEvent(e)) return;
      e.preventDefault();
      e.stopPropagation();
      dropzone.classList.add("is-dragover");
      if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    });
    importModal.addEventListener("dragleave", (e) => {
      if (!isFileDragEvent(e)) return;
      e.preventDefault();
      e.stopPropagation();
      modalDragDepth = Math.max(0, modalDragDepth - 1);
      if (modalDragDepth === 0) dropzone.classList.remove("is-dragover");
    });
    importModal.addEventListener("drop", (e) => {
      if (!isFileDragEvent(e)) return;
      e.preventDefault();
      e.stopPropagation();
      modalDragDepth = 0;
      dropzone.classList.remove("is-dragover");
      const f = extractDroppedFile(e);
      if (f) applySelectedImportFile(f);
    });
    $("btn-submit-import").addEventListener("click", submitImport);

    $("btn-new-chat").addEventListener("click", () => {
      sessionLoadSeq += 1;
      state.sessionId = genSessionId();
      writeLocal(STORAGE_KEYS.activeSession, NEW_CHAT_SENTINEL);
      state.messages = [];
      state.recentProblemIds = [];
      state.pendingUpload = null;
      closeBoard({ clearLast: true });
      renderUploadPreview();
      switchView("chat");
      renderChat();
      renderSessionList();
    });

    $("btn-close-board").addEventListener("click", () => closeBoard({ clearLast: false }));
    const reopenBtn = $("btn-reopen-board");
    if (reopenBtn) {
      reopenBtn.addEventListener("click", () => {
        if (state.lastBoardProblem && state.lastBoardProblem.id) {
          requestBoardForProblem(state.lastBoardProblem.id);
        }
      });
    }
    $("btn-toggle-hint").addEventListener("click", toggleHint);
    $("btn-toggle-official").addEventListener("click", toggleOfficial);
    $("btn-clear-anchor").addEventListener("click", () => {
      state.activeStepId = null;
      syncActiveStepCards();
      renderAnchorChip();
    });

    document.querySelectorAll(".fb-btn").forEach((btn) => {
      btn.addEventListener("click", () => handleBoardFeedback(btn.dataset.fb));
    });

    $("btn-cancel-review").addEventListener("click", () => {
      state.pendingReviewOutcome = null;
      $("review-drawer").classList.add("hidden");
    });
    $("btn-review-dismiss").addEventListener("click", () => {
      state.pendingReviewOutcome = null;
      $("review-drawer").classList.add("hidden");
    });
    $("btn-review-confirm").addEventListener("click", confirmReviewAttempt);

    const input = $("composer-input");
    $("composer-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const val = input.value;
      input.value = "";
      sendMessage(val);
    });
    input.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const val = input.value;
        input.value = "";
        sendMessage(val);
      }
    });

    // 原生支持 Ctrl+V 粘贴手写草稿纸/题目截图
    input.addEventListener("paste", (e) => {
      const items = e.clipboardData && e.clipboardData.items;
      if (!items) return;
      for (const item of items) {
        if (item.type && item.type.startsWith("image/")) {
          const file = item.getAsFile();
          if (file) {
            e.preventDefault();
            uploadImageFile(file);
            return;
          }
        }
      }
    });

    $("input-file").addEventListener("change", (e) => {
      const file = e.target.files && e.target.files[0];
      if (file) uploadImageFile(file);
      e.target.value = "";
    });

    $("btn-remove-upload").addEventListener("click", () => {
      state.pendingUpload = null;
      renderUploadPreview();
    });

    document.querySelectorAll(".intent-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!state.pendingUpload) return;
        state.pendingUpload.intent = btn.dataset.intent;
        renderUploadPreview();
      });
    });

    document.querySelectorAll("#map-filters .filter-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.mapFilter = btn.dataset.filter;
        renderMapView();
      });
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.close));
    });
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", (e) => {
        if (e.target === bd) closeModal(bd);
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        document.querySelectorAll(".modal-backdrop").forEach((bd) => closeModal(bd));
      }
    });
  }

  function initDesktopTitlebar() {
    const isDesktop =
      document.documentElement.classList.contains("is-desktop") ||
      Boolean(window.pywebview) ||
      Boolean(window.__YSC_DESKTOP__) ||
      navigator.userAgent.includes("YaoshuDesktop");
    if (!isDesktop) return;

    document.documentElement.classList.add("is-desktop");

    const getApi = () => (window.pywebview && window.pywebview.api ? window.pywebview.api : null);
    const setMaxState = (maximized) => {
      document.documentElement.classList.toggle("is-maximized", Boolean(maximized));
    };

    const btnClose = $("btn-win-close");
    const btnMin = $("btn-win-min");
    const btnMax = $("btn-win-max");

    if (btnClose) {
      btnClose.addEventListener("click", (e) => {
        e.stopPropagation();
        const api = getApi();
        if (api && api.close) api.close();
      });
    }
    if (btnMin) {
      btnMin.addEventListener("click", (e) => {
        e.stopPropagation();
        const api = getApi();
        if (api && api.minimize) api.minimize();
      });
    }
    if (btnMax) {
      btnMax.addEventListener("click", async (e) => {
        e.stopPropagation();
        const api = getApi();
        if (api && api.toggle_maximize) {
          const res = await api.toggle_maximize();
          if (res && typeof res.maximized === "boolean") setMaxState(res.maximized);
        }
      });
    }

    const bindDragRegion = (el) => {
      if (!el) return;
      let active = false;
      let pointerId = null;
      let inFlight = false;
      let pending = false;

      const flushMove = async () => {
        if (!active || inFlight) {
          if (active) pending = true;
          return;
        }
        const api = getApi();
        if (!api || !api.step_move) return;
        inFlight = true;
        pending = false;
        try {
          await api.step_move();
        } catch (_err) {
          /* ignore transient bridge errors */
        } finally {
          inFlight = false;
          if (active && pending) flushMove();
        }
      };

      const finishDrag = async () => {
        if (!active) return;
        active = false;
        pending = false;
        if (pointerId !== null) {
          try {
            el.releasePointerCapture(pointerId);
          } catch (_err) {}
          pointerId = null;
        }
        const api = getApi();
        if (api && api.end_window_action) {
          try {
            await api.end_window_action();
          } catch (_err) {}
        }
      };

      el.addEventListener("pointerdown", async (e) => {
        if (e.button !== 0 || e.detail > 1) return;
        if (e.target.closest(".mac-traffic-lights, button")) return;
        const api = getApi();
        if (!api || !api.begin_move) return;
        active = true;
        pointerId = e.pointerId;
        try {
          el.setPointerCapture(pointerId);
        } catch (_err) {}
        try {
          const res = await api.begin_move();
          if (res && res.maximized === false) setMaxState(false);
        } catch (_err) {
          await finishDrag();
        }
      });

      el.addEventListener("pointermove", (e) => {
        if (!active || e.pointerId !== pointerId) return;
        flushMove();
      });

      el.addEventListener("pointerup", (e) => {
        if (e.pointerId === pointerId) finishDrag();
      });
      el.addEventListener("pointercancel", (e) => {
        if (e.pointerId === pointerId) finishDrag();
      });

      el.addEventListener("dblclick", async (e) => {
        if (e.target.closest(".mac-traffic-lights, button")) return;
        await finishDrag();
        const api = getApi();
        if (api && api.toggle_maximize) {
          const res = await api.toggle_maximize();
          if (res && typeof res.maximized === "boolean") setMaxState(res.maximized);
        }
      });
    };

    bindDragRegion($("mac-titlebar-drag"));
    bindDragRegion($("mac-titlebar-left"));

    document.querySelectorAll(".win-resize-handle").forEach((handle) => {
      let active = false;
      let pointerId = null;
      let inFlight = false;
      let pending = false;

      const flushResize = async () => {
        if (!active || inFlight) {
          if (active) pending = true;
          return;
        }
        const api = getApi();
        if (!api || !api.step_resize) return;
        inFlight = true;
        pending = false;
        try {
          await api.step_resize();
        } catch (_err) {
          /* ignore */
        } finally {
          inFlight = false;
          if (active && pending) flushResize();
        }
      };

      const finishResize = async () => {
        if (!active) return;
        active = false;
        pending = false;
        if (pointerId !== null) {
          try {
            handle.releasePointerCapture(pointerId);
          } catch (_err) {}
          pointerId = null;
        }
        const api = getApi();
        if (api && api.end_window_action) {
          try {
            await api.end_window_action();
          } catch (_err) {}
        }
      };

      handle.addEventListener("pointerdown", async (e) => {
        if (e.button !== 0) return;
        const edge = handle.dataset.edge;
        const api = getApi();
        if (!api || !api.begin_resize || !edge) return;
        e.preventDefault();
        active = true;
        pointerId = e.pointerId;
        try {
          handle.setPointerCapture(pointerId);
        } catch (_err) {}
        try {
          const res = await api.begin_resize(edge);
          if (!res || !res.ok) await finishResize();
        } catch (_err) {
          await finishResize();
        }
      });

      handle.addEventListener("pointermove", (e) => {
        if (!active || e.pointerId !== pointerId) return;
        flushResize();
      });
      handle.addEventListener("pointerup", (e) => {
        if (e.pointerId === pointerId) finishResize();
      });
      handle.addEventListener("pointercancel", (e) => {
        if (e.pointerId === pointerId) finishResize();
      });
    });

    window.addEventListener("blur", () => {
      document.documentElement.classList.add("is-window-blurred");
    });
    window.addEventListener("focus", () => {
      document.documentElement.classList.remove("is-window-blurred");
    });
  }

  bindEvents();
  initDesktopTitlebar();
  window.addEventListener("pywebviewready", () => {
    document.documentElement.classList.add("is-desktop");
  });
  (async function init() {
    await loadSettingsIntoUI();
    await refreshRedBadgeSilent();
    const sessions = await refreshSessionList();
    const savedSid = readLocal(STORAGE_KEYS.activeSession);
    if (savedSid && savedSid !== NEW_CHAT_SENTINEL && sessions.some((s) => s.id === savedSid)) {
      await loadSessionById(savedSid);
    } else if (sessions.length > 0 && savedSid !== NEW_CHAT_SENTINEL) {
      await loadSessionById(sessions[0].id);
    } else {
      renderChat();
    }
  })();
})();
