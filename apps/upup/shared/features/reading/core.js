"use strict"
/**
 * reading/core.js —— 读书逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 reading 域，可注入测试替身。
 * 进度百分比与页码夹取都放 core（源 reading/index.js:90、166-186）。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const fmt = require("../../core/format.js")

const STATUS_ORDER = { reading: 0, wishlist: 1, paused: 2, finished: 3 }

/** 纯数据 → 视图条目；每次造新对象，不泄漏内部 state */
function toItem (r) {
  const status = constants.readingStatus(r.status)
  const total = Number(r.totalPages) || 0
  const current = clampPage(r.currentPage, total)
  return {
    id: r.id,
    title: r.title,
    author: r.author || "",
    color: status.color,
    status: r.status,
    statusLabel: status.label,
    current: current,
    total: total,
    percent: fmt.percent(current, total),
    rating: r.rating || 0,
    notes: r.notes || "",
    progressText: total > 0 ? current + " / " + total + " 页" : "未设总页数"
  }
}

/** 页码夹取到 [0, total]；total 为 0 时只夹取下限 */
function clampPage (value, total) {
  const n = Number(value) || 0
  if (n < 0) return 0
  if (total > 0 && n > total) return total
  return n
}

/** 在读 → 想读 → 搁置 → 已读（同 reading/index.js:70-75） */
function sortBooks (list) {
  return list.slice().sort(function (a, b) {
    const oa = STATUS_ORDER[a.status] === undefined ? 9 : STATUS_ORDER[a.status]
    const ob = STATUS_ORDER[b.status] === undefined ? 9 : STATUS_ORDER[b.status]
    if (oa !== ob) return oa - ob
    return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
  })
}

/**
 * 创建读书逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.reading

  function view () {
    const items = sortBooks(store.getAll()).map(toItem)
    return {
      title: "读书",
      items: items,
      count: items.length,
      readingCount: items.filter(function (i) { return i.status === "reading" }).length,
      finishedCount: items.filter(function (i) { return i.status === "finished" }).length
    }
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  /** 把输入整理成源页面 onSave 的 payload（reading/index.js:166-186） */
  function buildPayload (input) {
    const total = Math.max(0, Number(input.totalPages) || 0)
    const current = clampPage(input.currentPage, total)
    let status = input.status || "reading"
    if (total > 0 && current >= total) status = "finished"
    const payload = {
      title: String(input.title || "").trim(),
      author: String(input.author || "").trim(),
      totalPages: total,
      currentPage: current,
      status: status,
      rating: Number(input.rating) || 0,
      notes: String(input.notes || "").trim()
    }
    if (status === "finished") payload.finishedAt = new Date().toISOString()
    return payload
  }

  function add (payload) {
    const input = payload || {}
    if (!String(input.title || "").trim()) return view()
    store.add(buildPayload(input))
    return view()
  }

  function update (id, patch) {
    const item = store.find(id)
    if (!item) return view()
    const merged = Object.assign({}, item, patch || {})
    store.update(id, buildPayload(merged))
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  /** 更新当前页码；夹取与自动完成都在 core（同 stores.js:89-103） */
  function progress (id, page) {
    const item = store.find(id)
    if (!item) return view()
    const total = Number(item.totalPages) || 0
    const current = clampPage(page, total)
    const patch = { currentPage: current }
    if (total > 0 && current >= total) {
      patch.status = "finished"
      patch.finishedAt = new Date().toISOString()
    } else if (current > 0 && item.status === "wishlist") {
      patch.status = "reading"
      patch.startedAt = item.startedAt || new Date().toISOString()
    }
    store.update(id, patch)
    return view()
  }

  return {
    view: view, find: find, add: add,
    update: update, remove: remove, progress: progress
  }
}

module.exports = { create: create }
