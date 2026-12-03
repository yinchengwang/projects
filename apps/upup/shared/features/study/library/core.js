"use strict"
/**
 * study/library/core.js —— 单元库逻辑核（零 DOM）
 *
 * 数据来自 GET /study/api/units?track=&q=；过滤在服务端做，core 只把筛选条件
 * 原样带回去，不二次过滤。纯函数 buildLibraryView 负责整理行数据与各轨计数。
 *
 * UMD：浏览器里挂 root.StudyHubFeatures.library.Core，Node 下照常 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory()
  } else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.library = bucket.library || {})
    slot.Core = factory()
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  const TRACK_LABEL = { algorithm: "算法", database: "数据库", ai: "AI" }
  const STATUS_LABEL = { todo: "待学", draft: "草稿", verified: "已验证", rejected: "已驳回" }
  const STATUS_TONE = { todo: "", draft: "warn", verified: "ok", rejected: "bad" }
  const TRACK_FILTERS = [
    { key: "", label: "全部" },
    { key: "algorithm", label: "算法" },
    { key: "database", label: "数据库" },
    { key: "ai", label: "AI" },
  ]

  /** 接口响应 → 视图模型（纯函数，每次返回全新对象） */
  function buildLibraryView (payload, filter) {
    const p = payload || {}
    const f = filter || {}
    const items = Array.isArray(p.items) ? p.items : []
    const track = String(f.track || "")
    const q = String(f.q || "")

    const trackCounts = { algorithm: 0, database: 0, ai: 0 }
    const rows = items.map(function (it) {
      const itemTrack = String((it && it.track) || "")
      if (Object.prototype.hasOwnProperty.call(trackCounts, itemTrack)) {
        trackCounts[itemTrack] += 1
      }
      const status = String((it && it.status) || "todo")
      const id = String((it && it.id) || "")
      return {
        id: id,
        title: String((it && it.title) || "未命名单元"),
        track: itemTrack,
        trackLabel: TRACK_LABEL[itemTrack] || "未知轨道",
        kind: String((it && it.kind) || ""),
        kindLabel: String((it && it.kind) || "") === "problem" ? "算法题" : "知识卡",
        status: status,
        statusLabel: STATUS_LABEL[status] || status,
        statusTone: STATUS_TONE[status] || "",
        difficulty: String((it && it.difficulty) || ""),
        topics: Array.isArray(it && it.topics) ? it.topics.map(String) : [],
        href: "#/unit/" + encodeURIComponent(id).replace(/%3A/g, ":"),
      }
    })

    const isEmpty = rows.length === 0
    const hasFilter = track !== "" || q !== ""
    return {
      total: Number(p.total === undefined || p.total === null ? rows.length : p.total),
      count: rows.length,
      rows: rows,
      trackCounts: trackCounts,
      filter: { track: track, q: q },
      hasFilter: hasFilter,
      isEmpty: isEmpty,
      emptyHint: hasFilter
        ? "没有匹配的单元。换个关键词，或把轨道切回「全部」。"
        : "单元库还是空的。去供给流水线补内容，补完这里就有货了。",
    }
  }

  /**
   * 创建单元库逻辑核。
   * @param {{api: {getJson: Function}}} opts
   */
  function create (opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/library 核心需要注入 api")
    const api = options.api
    const state = { filter: { track: "", q: "" }, payload: null, loading: false, error: "" }

    function view () {
      const vm = buildLibraryView(state.payload, state.filter)
      vm.loading = state.loading
      vm.error = state.error
      return vm
    }

    /** 拉列表：筛选条件由调用方经 setFilter 写入，core 只做 URL 拼接 */
    function load () {
      state.loading = true
      state.error = ""
      const query = []
      if (state.filter.track) query.push("track=" + encodeURIComponent(state.filter.track))
      if (state.filter.q) query.push("q=" + encodeURIComponent(state.filter.q))
      const url = "/study/api/units" + (query.length ? "?" + query.join("&") : "")
      return api.getJson(url).then(function (data) {
        state.payload = data || {}
        state.loading = false
        return view()
      }).catch(function (err) {
        state.loading = false
        state.error = String((err && err.message) || err)
        return view()
      })
    }

    function setFilter (filter) {
      state.filter = {
        track: String((filter && filter.track) || ""),
        q: String((filter && filter.q) || ""),
      }
      return view()
    }

    return {
      view: view, load: load, setFilter: setFilter, state: state,
      buildLibraryView: buildLibraryView,
      TRACK_LABEL: TRACK_LABEL,
      TRACK_FILTERS: TRACK_FILTERS,
      STATUS_LABEL: STATUS_LABEL,
    }
  }

  return { create: create, buildLibraryView: buildLibraryView, TRACK_FILTERS: TRACK_FILTERS }
})
