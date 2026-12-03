"use strict"
/**
 * study/unit/core.js —— 单元学习逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/units/:id；五个动作：
 * POST /study/api/units/:id/judge {code,language}、/ask {}、/deepen {question}、/complete {}。
 * 题面 HTML 只解析成节点描述树（纯函数），不碰 DOM；渲染在 browser.js。
 * UMD：浏览器挂 root.StudyHubFeatures.unit.Core，Node 下 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    ;(bucket.unit = bucket.unit || {}).Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  const TRACK_LABEL = { algorithm: "算法", database: "数据库", ai: "AI" }
  const STATUS_LABEL = { todo: "待学", draft: "草稿", verified: "已验证", rejected: "已驳回" }
  const STATUS_TONE = { todo: "", draft: "warn", verified: "ok", rejected: "bad" }
  const VERDICT_TEXT = {
    pass: "通过", wrong_answer: "答案错误", timeout: "超时",
    compile_error: "编译失败", runtime_error: "运行时错误",
  }
  const VERDICT_TONE = {
    pass: "ok", wrong_answer: "bad", timeout: "warn", compile_error: "bad", runtime_error: "bad",
  }
  const DEMO_OUT_START = "─── demo 输出开始 ───"
  const DEMO_OUT_END = "─── demo 输出结束 ───"
  const VOID_TAGS = { br: true, hr: true, img: true, input: true, meta: true, link: true, col: true, source: true }
  const ENTITIES = {
    amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", "#39": "'", "#x27": "'",
  }

  function decodeEntities (text) {
    return String(text === null || text === undefined ? "" : text).replace(/&(#?[a-zA-Z0-9]+);/g, function (all, name) {
      if (name.charAt(0) === "#") {
        const hex = name.charAt(1) === "x" || name.charAt(1) === "X"
        const code = hex ? parseInt(name.slice(2), 16) : parseInt(name.slice(1), 10)
        if (Number.isFinite(code) && code > 0 && code <= 0x10ffff) {
          try { return String.fromCodePoint(code) } catch (e) { return all }
        }
        return all
      }
      const key = name.toLowerCase()
      return Object.prototype.hasOwnProperty.call(ENTITIES, key) ? ENTITIES[key] : all
    })
  }

  function parseAttrs (raw) {
    const attrs = {}
    const re = /([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*("([^"]*)"|'([^']*)'|([^\s"'>]+))/g
    let m
    while ((m = re.exec(String(raw || ""))) !== null) {
      const value = m[3] !== undefined ? m[3] : (m[4] !== undefined ? m[4] : (m[5] || ""))
      attrs[m[1].toLowerCase()] = decodeEntities(value)
    }
    return attrs
  }

  function parseHtmlNodes (html) {
    const text = String(html === null || html === undefined ? "" : html)
    const root = { tag: "#root", attrs: {}, children: [] }
    const stack = [root]
    const re = /<!--[\s\S]*?-->|<\/?([a-zA-Z][a-zA-Z0-9]*)((?:\s[^<>]*?)?)\/?>/g
    let last = 0
    let m
    function pushText (parent, raw) {
      const value = decodeEntities(raw)
      if (value !== "") parent.children.push({ tag: "#text", attrs: {}, children: [], text: value })
    }
    while ((m = re.exec(text)) !== null) {
      const chunk = text.slice(last, m.index)
      if (chunk) pushText(stack[stack.length - 1], chunk)
      last = re.lastIndex
      const raw = m[0]
      if (raw.slice(0, 4) === "<!--") continue
      if (raw.charAt(1) === "/") {
        const tag = String(m[1] || "").toLowerCase()
        for (let i = stack.length - 1; i > 0; i -= 1) {
          if (stack[i].tag === tag) { stack.length = i; break }
        }
        continue
      }
      const node = { tag: String(m[1] || "").toLowerCase(), attrs: parseAttrs(m[2] || ""), children: [] }
      stack[stack.length - 1].children.push(node)
      if (!VOID_TAGS[node.tag]) stack.push(node)
    }
    const tail = text.slice(last)
    if (tail) pushText(stack[stack.length - 1], tail)
    return root.children
  }

  function splitDemoOutput (stdout) {
    const text = String(stdout === null || stdout === undefined ? "" : stdout)
    const i = text.indexOf(DEMO_OUT_START)
    const j = text.indexOf(DEMO_OUT_END)
    if (i === -1 || j === -1 || j < i) return { demoOutput: "", rest: text, hasMarkers: false }
    const demoOutput = text.slice(i + DEMO_OUT_START.length, j)
      .replace(/^\r?\n/, "").replace(/\s+$/, "")
    const rest = (text.slice(0, i) + text.slice(j + DEMO_OUT_END.length)).trim()
    return { demoOutput: demoOutput, rest: rest, hasMarkers: true }
  }

  /** 单元 → 视图数据（纯函数） */
  function buildUnitView (unit, statementHtml, cases) {
    const u = unit || {}
    const entry = u.entry || {}
    const track = String(u.track || "")
    const kind = String(u.kind || "")
    const isProblem = kind === "problem"
    const status = String(u.status || "todo")
    const html = String(statementHtml === null || statementHtml === undefined ? "" : statementHtml)
    const totalCases = cases && Number.isFinite(Number(cases.total)) ? Number(cases.total) : null
    return {
      id: String(u.id || ""),
      title: String(u.title || "未命名单元"),
      track: track,
      trackLabel: TRACK_LABEL[track] || "未知轨道",
      kind: kind,
      kindLabel: isProblem ? "算法题" : "知识卡",
      isProblem: isProblem,
      graded: String(entry.graded || (isProblem ? "user" : "script")),
      status: status,
      statusLabel: STATUS_LABEL[status] || status,
      statusTone: STATUS_TONE[status] || "",
      difficulty: String(u.difficulty || ""),
      topics: Array.isArray(u.topics) ? u.topics.map(String) : [],
      subtracks: Array.isArray(u.subtracks) ? u.subtracks.map(String) : [],
      demoPath: String(entry.demo || ""),
      scriptPath: String(entry.script || ""),
      language: String(entry.language || (isProblem ? "cpp" : "python")),
      assertCount: totalCases === null ? (Array.isArray(u.asserts) ? u.asserts.length : 0) : totalCases,
      hasStatement: html.trim() !== "",
      statementNodes: parseHtmlNodes(html),
    }
  }

  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/unit 核心需要注入 api")
    const api = options.api
    const state = {
      id: "", unit: null, view: null, code: "", language: "python",
      result: null, llmText: "", doneText: "", loading: false, error: "",
    }

    function view () {
      const v = state.view || {}
      return Object.assign({}, v, {
        code: state.code, language: state.language, result: state.result,
        llmText: state.llmText, doneText: state.doneText,
        loading: state.loading, error: state.error,
        verdictLabel: state.result ? (VERDICT_TEXT[state.result.verdict] || state.result.verdict) : "",
        verdictTone: state.result ? (VERDICT_TONE[state.result.verdict] || "") : "",
      })
    }

    function load (id) {
      if (id !== undefined) state.id = String(id || "")
      state.loading = true
      state.error = ""
      if (!state.id) {
        state.loading = false
        state.error = "地址里没有单元编号。"
        return Promise.resolve(view())
      }
      return api.getJson("/study/api/units/" + encodeURIComponent(state.id)).then(function (payload) {
        const p = payload || {}
        state.unit = p.unit || {}
        state.language = state.unit.kind === "problem" ? "cpp" : "python"
        state.view = buildUnitView(state.unit, p.statement_html, p.cases)
        state.loading = false
        return view()
      }).catch(function (err) {
        state.loading = false
        state.error = String((err && err.message) || err)
        return view()
      })
    }

    function judge (body) {
      const payload = body || {}
      return api.postJson("/study/api/units/" + encodeURIComponent(state.id) + "/judge", {
        code: payload.code === undefined ? state.code : payload.code,
        language: payload.language || state.language,
      }).then(function (res) { state.result = res || null; return view() })
        .catch(function (err) {
          state.result = {
            verdict: "runtime_error", passed: 0, total: 0, durationMs: 0,
            message: String((err && err.message) || err), failed: null, stdout: "", stderr: "",
          }
          return view()
        })
    }

    function ask () {
      return api.postJson("/study/api/units/" + encodeURIComponent(state.id) + "/ask", {})
        .then(function (res) { state.llmText = String((res && res.text) || ""); return view() })
        .catch(function (err) { state.llmText = "问不了：" + String((err && err.message) || err); return view() })
    }

    function deepen (question) {
      return api.postJson("/study/api/units/" + encodeURIComponent(state.id) + "/deepen", {
        question: String(question || ""),
      }).then(function (res) { state.llmText = String((res && res.text) || ""); return view() })
        .catch(function (err) { state.llmText = "深挖不了：" + String((err && err.message) || err); return view() })
    }

    function complete () {
      return api.postJson("/study/api/units/" + encodeURIComponent(state.id) + "/complete", {})
        .then(function (res) {
          state.doneText = "已标记完成（" + String((res && res.lastAt) || "") + "）"
          return view()
        })
        .catch(function (err) { state.doneText = "标记失败：" + String((err && err.message) || err); return view() })
    }

    return {
      view: view, load: load, judge: judge, ask: ask, deepen: deepen, complete: complete, state: state,
      buildUnitView: buildUnitView, parseHtmlNodes: parseHtmlNodes,
      decodeEntities: decodeEntities, splitDemoOutput: splitDemoOutput,
      VERDICT_TEXT: VERDICT_TEXT, VERDICT_TONE: VERDICT_TONE,
      DEMO_OUT_START: DEMO_OUT_START, DEMO_OUT_END: DEMO_OUT_END,
    }
  }

  return {
    create: create, buildUnitView: buildUnitView, parseHtmlNodes: parseHtmlNodes,
    decodeEntities: decodeEntities, splitDemoOutput: splitDemoOutput,
  }
})
