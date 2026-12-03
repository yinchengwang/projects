"use strict"
/**
 * aitimer/series/core.js —— 每日一特性系列列表逻辑核（零 DOM）
 *
 * 数据在磁盘上，前端只能经 /api/aitimer/index 取；core 注入 api.getIndex()
 * （fake 测试）或直接注入 index。不 require client/、不碰 fs。
 * findSeries 与 plainText 的口径照搬源页面 client/aitimer/pages/series.js。
 */

/** 把一行 Markdown 摘成纯文本（系列名/简介用） */
function plainText (text) {
  if (!text) return ""
  return String(text)
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/\*([^*]+)\*/g, "$1")
    .replace(/~~([^~]+)~~/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/\[\[([^\]]+)\]\]/g, "$1")
    .trim()
}

function findSeries (collections, seriesId) {
  const list = collections || []
  for (let i = 0; i < list.length; i++) {
    const items = list[i].docs || []
    for (let j = 0; j < items.length; j++) {
      const s = items[j]
      if (s && s.id === seriesId && Array.isArray(s.docs)) return s
    }
  }
  return null
}

/**
 * @param {{seriesId?: string, index?: object, api?: object}} opts
 * @returns {{view: Function, refresh: Function}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.index && !(options.api && typeof options.api.getIndex === "function")) {
    throw new Error("series 核心需要注入 index 或 api")
  }
  const state = {
    seriesId: options.seriesId || "",
    index: options.index || null,
    api: options.api || null,
    loading: false,
    error: ""
  }

  function view () {
    const collections = (state.index && state.index.collections) || []
    const found = findSeries(collections, state.seriesId)
    const series = found ? {
      id: found.id,
      name: plainText(found.name || found.id),
      desc: plainText(found.desc || "")
    } : null
    const docs = found ? (found.docs || []).map(function (d) {
      const meta = Object.assign({}, d.meta || {})
      if (Array.isArray(meta.tags)) meta.tags = meta.tags.slice()
      return {
        id: d.id, title: d.title || d.id, date: d.date || "",
        isIndex: !!d.isIndex, meta: meta
      }
    }) : []
    return {
      title: "每日一特性",
      loading: state.loading,
      error: state.error,
      seriesId: state.seriesId,
      series: series,
      docs: docs
    }
  }

  /** 拉索引；seriesId 可传入（同源页面从地址栏读后传入） */
  function refresh (seriesId) {
    if (seriesId) state.seriesId = seriesId
    if (!state.seriesId) {
      state.loading = false
      state.error = "地址栏缺少 series id 参数"
      return Promise.resolve(view())
    }
    if (!state.index) {
      state.loading = true
      state.error = ""
      return Promise.resolve(state.api.getIndex()).then(function (index) {
        state.index = index || null
        state.loading = false
        return view()
      }).catch(function (err) {
        state.loading = false
        state.error = (err && err.message) || "未知错误"
        return view()
      })
    }
    state.loading = false
    return Promise.resolve(view())
  }

  return { view: view, refresh: refresh }
}

module.exports = { create: create }
