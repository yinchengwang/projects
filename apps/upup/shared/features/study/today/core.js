"use strict"
/**
 * study/today/core.js —— 今日页逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/next、/progress、/health。core 负责整理下一动作、
 * 今日进度与环境健康，api 注入后可测。
 * UMD：浏览器挂 root.StudyHubFeatures.today.Core，Node 下 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    ;(bucket.today = bucket.today || {}).Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  const KIND_TEXT = { review: "到期复习", round: "推进轮次", explore: "主动探索" }

  /** 进度 → 百分比（配额用完时封顶 100） */
  function quotaPercent (progress) {
    const quota = (progress && progress.quota) || {}
    const limit = Math.max(1, Number(quota.limitQuestions) || 1)
    return Math.min(100, Math.round((Number(quota.questions) || 0) / limit * 100))
  }

  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/today 核心需要注入 api")
    const api = options.api
    const state = { next: null, progress: null, health: null, loading: false, error: "" }

    function view () {
      const next = state.next || {}
      const action = next.action || null
      const progress = state.progress || {}
      const health = state.health || {}
      const quota = progress.quota || {}
      const learning = health.learning || {}
      const bank = health.bank || {}
      return {
        action: action ? Object.assign({}, action) : null,
        actionLabel: action ? (KIND_TEXT[action.kind] || action.kind) : "",
        reviewQueueLength: (next && next.reviewQueueLength) || 0,
        // 一律浅拷贝：vm 是给调用方读的，直接暴露内部对象会让
        // 「改 vm」变成「改内部状态」，下一次 view() 就悄悄变了。
        // progress.quota 与 health.learning/bank 是唯一被渲染读到的嵌套层，
        // 单独再拷一层就够（不引入深拷贝工具）。
        progress: Object.assign({}, progress, { quota: Object.assign({}, quota) }),
        solved: (progress && progress.solved) || 0,
        reviewed: (progress && progress.reviewed) || 0,
        reviewMinutes: (progress && progress.reviewMinutes) || 0,
        quota: Object.assign({}, quota),
        quotaPercent: quotaPercent(progress),
        health: Object.assign({}, health, {
          learning: Object.assign({}, learning),
          bank: Object.assign({}, bank),
        }),
        learning: Object.assign({}, learning),
        bank: Object.assign({}, bank),
        learningOk: !!learning.ok,
        loading: state.loading,
        error: state.error,
      }
    }

    function load () {
      state.loading = true
      state.error = ""
      return Promise.all([
        api.getJson("/study/api/next"),
        api.getJson("/study/api/progress"),
        api.getJson("/study/api/health"),
      ]).then(function (r) {
        state.next = r[0] || {}
        state.progress = r[1] || {}
        state.health = r[2] || {}
        state.loading = false
        return view()
      }).catch(function (err) {
        state.loading = false
        state.error = String((err && err.message) || err)
        return view()
      })
    }

    return { view: view, load: load, state: state, quotaPercent: quotaPercent }
  }

  return { create: create, quotaPercent: quotaPercent }
})
