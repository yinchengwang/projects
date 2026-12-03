"use strict"
/**
 * study/answer/core.js —— 作答逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/bank、/study/api/units/:id；写动作 POST
 * /study/api/units/:id/judge {code,language}、/study/api/correction {problemId,text}。
 *
 * 口径来源：P2 起旧的 GET /study/api/problem/:id 与 POST /study/api/attempt 已下线
 * （见 server/study/api.js:8-11、api-units.js:129-132、api-unit-run.js:148-217），
 * 真实端点是单元路由。view 的字段名保持不变（problem / statement / samples / totalCases），
 * 只把取值来源改成单元响应：{unit, statement_html, cases}。
 *
 * 页面已退役（P2），本功能类只作为可测实现保留。
 * UMD：浏览器挂 root.StudyHubFeatures.answer.Core，Node 下 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    ;(bucket.answer = bucket.answer || {}).Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  const TONE_BY_VERDICT = { pass: "ok", wrong_answer: "bad", timeout: "warn", compile_error: "bad", runtime_error: "bad" }
  const VERDICT_TEXT = { pass: "通过", wrong_answer: "答案错误", timeout: "超时", compile_error: "编译失败", runtime_error: "运行时错误" }
  const PANEL_TEXT_LIMIT = 400

  function truncate (text, limit) {
    const s = String(text === null || text === undefined ? "" : text)
    return s.length <= limit ? s : s.slice(0, limit) + "\n…（已截断，原文共 " + s.length + " 字符）"
  }

  function describeSourceLink (item) {
    const url = String((item && item.url) || "").trim()
    const searchUrl = String((item && item.searchUrl) || "").trim()
    if (url) return { url: url, label: "去原题", kind: "direct" }
    if (searchUrl) return { url: searchUrl, label: "去源站搜索", kind: "search" }
    return { url: "", label: "暂无链接", kind: "none" }
  }

  function describePanel (result) {
    const r = result || {}
    const verdict = String(r.verdict || "")
    const failedCase = r.failedCase || null
    return {
      verdict: verdict,
      tone: TONE_BY_VERDICT[verdict] || "",
      title: String(r.message || ""),
      rows: [
        { label: "用例", value: String(r.passedCases || 0) + " / " + String(r.totalCases || 0) + " 通过" },
        { label: "耗时", value: String(r.durationMs || 0) + " ms" },
      ],
      failed: failedCase ? {
        index: failedCase.index,
        input: truncate(failedCase.input, PANEL_TEXT_LIMIT),
        expected: truncate(failedCase.expected, PANEL_TEXT_LIMIT),
        actual: truncate(failedCase.actual, PANEL_TEXT_LIMIT),
      } : null,
      compilerOutput: truncate(r.compilerOutput || "", PANEL_TEXT_LIMIT * 3),
    }
  }

  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/answer 核心需要注入 api")
    const api = options.api
    const state = { problemId: "", problem: null, bank: null, verdict: null, correction: null, error: "" }

    function view () {
      const problem = state.problem || {}
      const samples = (problem.cases && problem.cases.sample) || []
      const total = (problem.cases && problem.cases.total) || 0
      return {
        problemId: state.problemId,
        problem: problem,
        bank: state.bank,
        bankCount: state.bank && Array.isArray(state.bank.items) ? state.bank.items.length : 0,
        statement: String(problem.statement || "").trim(),
        sourceLink: describeSourceLink(problem),
        samples: samples,
        totalCases: total,
        verdict: state.verdict,
        verdictPanel: describePanel(state.verdict),
        correction: state.correction,
        error: state.error,
      }
    }

    function loadBank () {
      return api.getJson("/study/api/bank").then(function (bank) { state.bank = bank || {}; return view() })
        .catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    function load (id) {
      if (id !== undefined) state.problemId = String(id || "")
      // 真实端点：GET /study/api/units/:id → {unit, statement_html, cases}
      return api.getJson("/study/api/units/" + encodeURIComponent(state.problemId)).then(function (payload) {
        // view 仍按「problem」口径取字段（problem.title / problem.cases / problem.statement），
        // 这里把单元响应摊平成同一形状，退役页与旧断言都不用改字段名。
        const p = payload || {}
        const unit = p.unit || {}
        state.problem = Object.assign({}, unit, {
          // 单元接口同时给 markdown 原文与渲染后的 HTML，优先原文（页面按纯文本 pre 显示）
          statement: String(unit.statement || p.statement_html || ""),
          cases: p.cases || null,
        })
        state.error = ""
        return view()
      }).catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    function attempt (body) {
      const payload = body || {}
      // 真实端点与 body 口径：POST /study/api/units/:id/judge {code, language}
      return api.postJson("/study/api/units/" + encodeURIComponent(state.problemId) + "/judge", {
        code: String(payload.code || ""),
        language: payload.language || "cpp",
      }).then(function (res) {
        // 判题响应是 {verdict, passed, total, durationMs, message, failed, ...}，
        // 面板纯函数读的是 passedCases / totalCases / failedCase，这里对齐字段。
        const r = res || {}
        state.verdict = Object.assign({}, r, {
          passedCases: r.passed !== undefined ? r.passed : r.passedCases,
          totalCases: r.total !== undefined ? r.total : r.totalCases,
          failedCase: r.failed !== undefined ? r.failed : r.failedCase,
        })
        return view()
      })
        .catch(function (err) {
          state.verdict = { verdict: "runtime_error", message: String((err && err.message) || err) }
          return view()
        })
    }

    function correct (text) {
      return api.postJson("/study/api/correction", { problemId: state.problemId, text: String(text || "") })
        .then(function (res) { state.correction = res || null; return view() })
        .catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    return {
      view: view, loadBank: loadBank, load: load, attempt: attempt, correct: correct, state: state,
      describePanel: describePanel, describeSourceLink: describeSourceLink, truncate: truncate,
      TONE_BY_VERDICT: TONE_BY_VERDICT, PANEL_TEXT_LIMIT: PANEL_TEXT_LIMIT,
    }
  }

  return {
    create: create, describePanel: describePanel, describeSourceLink: describeSourceLink,
    truncate: truncate, TONE_BY_VERDICT: TONE_BY_VERDICT, PANEL_TEXT_LIMIT: PANEL_TEXT_LIMIT,
  }
})
