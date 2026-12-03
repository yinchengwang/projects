"use strict"
/**
 * study/rounds/core.js —— 轮次清单逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/rounds；写动作 PATCH
 * /study/api/rounds/:id/items/:itemId {status,doneDate}。
 * 页面已退役（P3），功能类保留可测。
 * UMD：浏览器挂 root.StudyHubFeatures.rounds.Core，Node 下 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    ;(bucket.rounds = bucket.rounds || {}).Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  /** 今天的日期（写完成时间用；纯数据，不碰 DOM） */
  function today () {
    const now = new Date()
    const m = String(now.getMonth() + 1).padStart(2, "0")
    const d = String(now.getDate()).padStart(2, "0")
    return now.getFullYear() + "-" + m + "-" + d
  }

  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/rounds 核心需要注入 api")
    const api = options.api
    const state = {
      data: null, currentRoundId: "", focusItemId: "", writes: {}, error: "", patchApi: null,
    }

    function view () {
      const data = state.data || {}
      const rounds = Array.isArray(data.rounds) ? data.rounds : []
      const ordered = rounds.slice().sort(function (a, b) {
        if (a.id === state.currentRoundId) return -1
        if (b.id === state.currentRoundId) return 1
        return 0
      })
      return {
        rounds: ordered,
        rawRounds: rounds,
        warnings: Array.isArray(data.warnings) ? data.warnings : [],
        currentRoundId: state.currentRoundId,
        focusItemId: state.focusItemId,
        writes: Object.assign({}, state.writes),
        error: state.error,
      }
    }

    function load () {
      return api.getJson("/study/api/rounds").then(function (data) {
        state.data = data || {}
        state.error = ""
        return view()
      }).catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    /** 勾选写回：真实路径是 PATCH（api 可注入 patchJson） */
    function setItem (roundId, itemId, done, doneDate) {
      const patch = state.patchApi || api.patchJson || api.postJson
      const date = done ? (doneDate || today()) : ""
      return patch("/study/api/rounds/" + encodeURIComponent(roundId) + "/items/" + encodeURIComponent(itemId), {
        status: done ? "done" : "todo", doneDate: date,
      }).then(function (res) {
        state.writes[itemId] = Object.assign({ done: done, doneDate: date }, res || {})
        return view()
      }).catch(function (err) { state.error = String((err && err.message) || err); return view() })
    }

    return {
      view: view, load: load, setItem: setItem, state: state, today: today,
    }
  }

  return { create: create, today: today }
})
