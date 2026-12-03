"use strict"
/**
 * study/review/core.js —— 间隔复习逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/next；写动作 POST /study/api/review/:id/grade {quality}。
 * 四个直觉档 → SM-2 quality：1/2/3/5。页面已退役（P3），功能类保留可测。
 * UMD：浏览器挂 root.StudyHubFeatures.review.Core，Node 下 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    ;(bucket.review = bucket.review || {}).Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  const BUTTONS = [
    { label: "完全忘了", quality: 1 },
    { label: "想很久", quality: 2 },
    { label: "有点印象", quality: 3 },
    { label: "秒答", quality: 5 },
  ]

  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/review 核心需要注入 api")
    const api = options.api
    const state = { next: null, grade: null, error: "" }

    function view () {
      const next = state.next || {}
      const action = next.action || null
      return {
        action: action,
        reviewable: !!action && action.kind === "review",
        reviewQueueLength: (next && next.reviewQueueLength) || 0,
        buttons: BUTTONS.map(function (b) { return Object.assign({}, b) }),
        grade: state.grade,
        error: state.error,
      }
    }

    function load () {
      return api.getJson("/study/api/next").then(function (next) {
        state.next = next || {}
        state.error = ""
        return view()
      }).catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    function grade (quality) {
      const q = Number(quality)
      if (BUTTONS.map(function (b) { return b.quality }).indexOf(q) === -1) {
        return Promise.resolve(view())
      }
      const id = String(((state.next || {}).action || {}).problemId || "")
      return api.postJson("/study/api/review/" + encodeURIComponent(id) + "/grade", { quality: q })
        .then(function (res) { state.grade = res || {}; return view() })
        .catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    return { view: view, load: load, grade: grade, state: state, BUTTONS: BUTTONS }
  }

  return { create: create, BUTTONS: BUTTONS }
})
