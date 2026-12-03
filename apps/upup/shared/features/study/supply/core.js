"use strict"
/**
 * study/supply/core.js —— 供给逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/supply/status；写动作 POST /study/api/supply/review/:id
 * {passed,note}。缺口只读（补缺口跑命令行），抽检只对已达标单元开放。
 * UMD：浏览器挂 root.StudyHubFeatures.supply.Core，Node 下 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    ;(bucket.supply = bucket.supply || {}).Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  const GAP_LABELS = {
    asserts: "缺断言脚本", statement: "缺讲解正文", cases: "缺测试用例", solution: "缺参考解法",
  }
  const TRACK_LABELS = { algorithm: "算法", database: "数据库", ai: "AI" }
  const STATUS_LABELS = { todo: "待补内容", draft: "待校验", verified: "已验证", rejected: "已打回" }

  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/supply 核心需要注入 api")
    const api = options.api
    const state = { status: null, reviews: {}, notice: "", error: "" }

    function view () {
      const data = state.status || {}
      const tracks = Array.isArray(data.tracks) ? data.tracks : []
      const gaps = Array.isArray(data.gaps) ? data.gaps : []
      const reviewable = Array.isArray(data.reviewable) ? data.reviewable : []
      const totals = { todo: 0, draft: 0, verified: 0, rejected: 0 }
      tracks.forEach(function (item) {
        totals.todo += Number(item.todo || 0)
        totals.draft += Number(item.draft || 0)
        totals.verified += Number(item.verified || 0)
        totals.rejected += Number(item.rejected || 0)
      })
      const gapCounts = {}
      gaps.forEach(function (gap) {
        ;(gap.missing || []).forEach(function (kind) {
          gapCounts[kind] = (gapCounts[kind] || 0) + 1
        })
      })
      return {
        // 浅拷贝一份：vm 直接指向 state.status 的数组，调用方改 vm 就等于改内部状态
        tracks: tracks.map(function (item) { return Object.assign({}, item) }),
        gaps: gaps.map(function (gap) { return Object.assign({}, gap) }),
        gapCounts: gapCounts,
        reviewable: reviewable.map(function (item) { return Object.assign({}, item) }),
        warnings: (Array.isArray(data.warnings) ? data.warnings : []).slice(),
        totals: totals,
        reviews: Object.assign({}, state.reviews),
        notice: state.notice,
        error: state.error,
      }
    }

    function load () {
      return api.getJson("/study/api/supply/status").then(function (status) {
        state.status = status || {}
        state.error = ""
        return view()
      }).catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    function review (id, passed, note) {
      const key = String(id || "")
      if (!key) return Promise.resolve(view())
      state.notice = "正在写回 " + key + "……"
      return api.postJson("/study/api/supply/review/" + encodeURIComponent(key), {
        passed: passed === true, note: String(note || ""),
      }).then(function (res) {
        state.reviews[key] = Object.assign({ passed: passed === true }, res || {})
        state.notice = "已写回 " + key + (passed ? "：通过" : "：打回")
        return view()
      }).catch(function (err) {
        state.notice = "写回失败：" + String((err && err.message) || err)
        state.error = state.notice
        return view()
      })
    }

    return {
      view: view, load: load, review: review, state: state,
      GAP_LABELS: GAP_LABELS, TRACK_LABELS: TRACK_LABELS, STATUS_LABELS: STATUS_LABELS,
    }
  }

  return { create: create, GAP_LABELS: GAP_LABELS, TRACK_LABELS: TRACK_LABELS }
})
