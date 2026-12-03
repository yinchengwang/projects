"use strict"
/**
 * study/answer/core.js —— 作答逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/bank、/study/api/problem/:id；写动作 POST
 * /study/api/attempt {problemId,code,language,mode}、/study/api/correction {problemId,text}。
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
      return api.getJson("/study/api/problem/" + encodeURIComponent(state.problemId)).then(function (problem) {
        state.problem = problem || {}
        state.error = ""
        return view()
      }).catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    function attempt (body) {
      const payload = body || {}
      return api.postJson("/study/api/attempt", {
        problemId: state.problemId,
        code: String(payload.code || ""),
        language: payload.language || "cpp",
        mode: payload.mode || "solve",
      }).then(function (result) { state.verdict = result || null; return view() })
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
