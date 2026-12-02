"use strict"
/**
 * knowledge/excerpt/core.js —— 摘抄管理逻辑核（零 DOM）
 *
 * 数据来自 shared/knowledge/stores.js 的 excerpts 列表域：除 list store 的
 * getAll/find/add/update/remove 外还有 addExcerpt/toggleFavorite/setStatus/derive。
 * core 调这些真实方法，测试里由本地 fake 提供同名方法（不改 fakes.js）。
 * 对外 vm 字段沿用源页面真实字段：content/book/statusLabel/favorite/date/book/tags/stats。
 */

const khStores = require("../../../knowledge/stores.js")
const khc = require("../../../knowledge/kh-constants.js")
const dateUtil = require("../../../core/date.js")

/**
 * @param {{store?: object}} [opts]
 * @returns {{view: Function, search: Function, filterBook: Function, filterTag: Function,
 *            toggleFavorite: Function, cycleStatus: Function, add: Function, remove: Function}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.excerpts
  const state = { query: "", filterBook: "", filterTag: "" }

  function toItem (e) {
    const meta = khc.excerptStatus(e.status)
    return {
      id: e.id,
      content: e.content,
      book: e.book,
      note: e.note,
      favorite: !!e.favorite,
      status: e.status,
      statusLabel: meta.label,
      statusColor: meta.color,
      tags: (e.tags || []).slice(),
      date: dateUtil.formatRelative(e.createdAt)
    }
  }

  function view () {
    const q = String(state.query || "").trim().toLowerCase()
    let list = store.getAll()
    if (state.filterBook) list = list.filter(function (e) { return e.book === state.filterBook })
    if (state.filterTag) list = list.filter(function (e) { return (e.tags || []).indexOf(state.filterTag) >= 0 })
    if (q) {
      list = list.filter(function (e) {
        return String(e.content || "").toLowerCase().indexOf(q) >= 0 ||
          String(e.book || "").toLowerCase().indexOf(q) >= 0
      })
    }
    const der = store.derive()
    return {
      items: list.map(toItem),
      books: der.books.slice(),
      tags: der.tags.slice(),
      stats: Object.assign({}, der.stats),
      query: state.query,
      filterBook: state.filterBook,
      filterTag: state.filterTag
    }
  }

  function search (text) { state.query = String(text || ""); return view() }
  function filterBook (book) { state.filterBook = String(book || ""); return view() }
  function filterTag (tag) { state.filterTag = String(tag || ""); return view() }

  function toggleFavorite (id) {
    if (store.toggleFavorite) store.toggleFavorite(id)
    else {
      const item = store.find(id)
      if (item) store.update(id, { favorite: !item.favorite })
    }
    return view()
  }

  function cycleStatus (id) {
    const cur = store.find(id)
    if (!cur) return view()
    const keys = khc.EXCERPT_STATUS.map(function (s) { return s.key })
    const next = keys[(keys.indexOf(cur.status) + 1) % keys.length]
    if (store.setStatus) store.setStatus(id, next)
    else store.update(id, { status: next })
    return view()
  }

  function add (input) {
    const payload = input || {}
    const content = String(payload.content || "").trim()
    if (!content) return view()
    const excerpt = {
      content: content,
      book: String(payload.book || "").trim(),
      tags: Array.isArray(payload.tags) ? payload.tags.slice() : [],
      note: String(payload.note || "").trim(),
      status: payload.status || "reading",
      createdAt: new Date().toISOString()
    }
    if (store.addExcerpt) store.addExcerpt(excerpt)
    else store.add(excerpt)
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  return {
    view: view, search: search, filterBook: filterBook, filterTag: filterTag,
    toggleFavorite: toggleFavorite, cycleStatus: cycleStatus, add: add, remove: remove
  }
}

module.exports = { create: create }
