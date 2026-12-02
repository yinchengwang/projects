"use strict"
/**
 * notes/core.js —— 技术笔记逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 techNotes 域，可注入测试替身。
 * vm 字段沿用简报口径 excerpt（源页面叫 preview，摘要截断长度取源页面真实的 60）。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const dateUtil = require("../../core/date.js")
const md = require("../../core/md.js")

/** 把原始数据映射为视图条目；每次都造新对象，不泄漏内部 state */
function toItem (n) {
  const cat = constants.techCategory(n.category)
  return {
    id: n.id,
    title: n.title,
    excerpt: md.preview(n.content, 60),
    categoryLabel: cat.label,
    color: cat.color,
    time: dateUtil.formatRelative(n.updatedAt || n.createdAt),
    tags: (n.tags || []).slice(0, 3),
    pinned: !!n.pinned
  }
}

/** 置顶优先，其次按更新时间倒序（同 notes/index.js:55-60） */
function sortNotes (list) {
  return list.slice().sort(function (a, b) {
    if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1
    const ta = new Date(a.updatedAt || a.createdAt || 0).getTime()
    const tb = new Date(b.updatedAt || b.createdAt || 0).getTime()
    return tb - ta
  })
}

/**
 * 创建笔记逻辑核。
 * @param {{store?: object}} [opts]
 * @returns {{view: Function, find: Function, add: Function, update: Function,
 *            remove: Function, togglePin: Function}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.techNotes

  function view (id) {
    const all = store.getAll()
    const items = sortNotes(all).map(toItem)
    const vm = {
      title: "技术笔记",
      items: items,
      count: items.length,
      pinnedCount: items.filter(function (i) { return i.pinned }).length
    }
    // 详情页传 id 时返回单条详情视图（源 notes/detail.js:56-65）
    if (id) {
      const found = store.find(id)
      vm.detail = found ? Object.assign({}, found) : null
    }
    return vm
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  function add (payload) {
    const input = payload || {}
    const title = String(input.title || "").trim()
    const content = String(input.content || "").trim()
    if (!title || !content) return view()
    store.add({
      title: title,
      content: content,
      category: input.category || "frontend",
      tags: Array.isArray(input.tags) ? input.tags.slice() : [],
      pinned: !!input.pinned,
      updatedAt: new Date().toISOString()
    })
    return view()
  }

  function update (id, patch) {
    store.update(id, patch || {})
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  function togglePin (id) {
    const item = store.find(id)
    if (item) store.update(id, { pinned: !item.pinned })
    return view()
  }

  return {
    view: view, find: find, add: add, update: update,
    remove: remove, togglePin: togglePin
  }
}

module.exports = { create: create }
