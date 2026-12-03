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
        action: action,
        actionLabel: action ? (KIND_TEXT[action.kind] || action.kind) : "",
        reviewQueueLength: (next && next.reviewQueueLength) || 0,
        progress: progress,
        solved: (progress && progress.solved) || 0,
        reviewed: (progress && progress.reviewed) || 0,
        reviewMinutes: (progress && progress.reviewMinutes) || 0,
        quota: quota,
        quotaPercent: quotaPercent(progress),
        health: health,
        learning: learning,
        bank: bank,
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
