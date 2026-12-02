"use strict"
/**
 * insights/core.js —— 闪念逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 insights 域，可注入测试替身。
 * 排序、置顶开关都在 core（同 insights/index.js:75-96、133-135）。
 */

const stores = require("../../workbench/stores.js")
const dateUtil = require("../../core/date.js")

/** 纯数据 → 视图条目；每次造新对象 */
function toItem (i) {
  return {
    id: i.id,
    content: i.content,
    tags: (i.tags || []).slice(),
    pinned: !!i.pinned,
    archived: !!i.archived,
    time: dateUtil.formatRelative(i.createdAt)
  }
}

/** 置顶优先 → 未归档优先 → 创建时间倒序（同 insights/index.js:75-79） */
function sortInsights (list) {
  return list.slice().sort(function (a, b) {
    if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1
    if (!!a.archived !== !!b.archived) return a.archived ? 1 : -1
    return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
  })
}

/**
 * 创建闪念逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.insights

  function view () {
    const items = sortInsights(store.getAll()).map(toItem)
    return {
      title: "闪念",
      items: items,
      count: items.length,
      pinnedCount: items.filter(function (i) { return i.pinned }).length
    }
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  function add (payload) {
    const input = payload || {}
    const content = String(input.content || "").trim()
    if (!content) return view()
    store.add({
      content: content,
      tags: Array.isArray(input.tags) ? input.tags.slice() : [],
      pinned: !!input.pinned,
      archived: !!input.archived
    })
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  function togglePin (id) {
    const item = store.find(id)
    if (item) store.update(id, { pinned: !item.pinned })
    return view()
  }

  return {
    view: view, find: find, add: add,
    remove: remove, togglePin: togglePin
  }
}

module.exports = { create: create }
