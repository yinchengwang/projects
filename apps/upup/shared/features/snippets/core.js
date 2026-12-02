"use strict"
/**
 * snippets/core.js —— 代码片段逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 snippets 域，可注入测试替身。
 * copy() 只返回待复制的代码，实际剪贴板写入在 browser.js 里走 platform。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const dateUtil = require("../../core/date.js")
const md = require("../../core/md.js")

function toItem (s) {
  const lang = constants.language(s.language)
  return {
    id: s.id,
    title: s.title,
    excerpt: md.preview(s.description || s.code || "", 60),
    languageLabel: lang.label,
    color: lang.color,
    lineCount: String(s.code || "").split("\n").length,
    time: dateUtil.formatRelative(s.createdAt),
    tags: (s.tags || []).slice(0, 3),
    favorite: !!s.favorite
  }
}

/** 收藏优先，其次按创建时间倒序（同 snippets/index.js:54-57） */
function sortSnippets (list) {
  return list.slice().sort(function (a, b) {
    if (!!a.favorite !== !!b.favorite) return a.favorite ? -1 : 1
    return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
  })
}

/**
 * 创建代码片段逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.snippets

  function view () {
    const items = sortSnippets(store.getAll()).map(toItem)
    return {
      title: "代码片段",
      items: items,
      count: items.length,
      favoriteCount: items.filter(function (i) { return i.favorite }).length
    }
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  function add (payload) {
    const input = payload || {}
    const title = String(input.title || "").trim()
    const code = String(input.code || "")
    if (!title || !code.trim()) return view()
    store.add({
      title: title,
      code: code,
      language: input.language || "typescript",
      description: String(input.description || "").trim(),
      tags: Array.isArray(input.tags) ? input.tags.slice() : [],
      favorite: !!input.favorite
    })
    return view()
  }

  function update (id, patch) { store.update(id, patch || {}); return view() }
  function remove (id) { store.remove(id); return view() }

  function toggle (id) {
    const item = store.find(id)
    if (item) store.update(id, { favorite: !item.favorite })
    return view()
  }

  /** 复制动作在 core 里只返回待复制内容，不碰剪贴板 */
  function copy (id) {
    const item = store.find(id)
    return { id: id, code: item ? String(item.code || "") : "" }
  }

  return {
    view: view, find: find, add: add, update: update,
    remove: remove, toggle: toggle, copy: copy
  }
}

module.exports = { create: create }
