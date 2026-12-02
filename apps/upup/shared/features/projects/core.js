"use strict"
/**
 * projects/core.js —— 项目集逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 projects 域，可注入测试替身。
 * 进度百分比放 core（用 shared/core/format.js 的 percent，夹取到 0-100）。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const fmt = require("../../core/format.js")

const STATUS_ORDER = { active: 0, wip: 1, archived: 2 }

/** 纯数据 → 视图条目；每次造新对象 */
function toItem (p) {
  const status = constants.projectStatus(p.status)
  const progress = Number(p.progress) || 0
  return {
    id: p.id,
    name: p.name,
    description: p.description || "",
    color: status.color,
    statusLabel: status.label,
    status: p.status,
    techStack: (p.techStack || []).slice(0, 4),
    highlights: (p.highlights || []).slice(0, 2),
    stars: p.stars || 0,
    repoUrl: p.repoUrl || "",
    demoUrl: p.demoUrl || "",
    progress: progress,
    percent: fmt.percent(progress, 100)
  }
}

/** 进行中 → 开发中 → 已归档（同 projects/index.js:82-87） */
function sortProjects (list) {
  return list.slice().sort(function (a, b) {
    const oa = STATUS_ORDER[a.status] === undefined ? 9 : STATUS_ORDER[a.status]
    const ob = STATUS_ORDER[b.status] === undefined ? 9 : STATUS_ORDER[b.status]
    if (oa !== ob) return oa - ob
    return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
  })
}

/** 逗号/顿号拆分技术栈，换行拆分亮点（同 projects/index.js:177-185） */
function splitList (text, sep) {
  return String(text || "")
    .split(sep)
    .map(function (s) { return s.trim() })
    .filter(function (s) { return !!s })
}

/** 输入 → store payload（字段沿用源页面 onSave） */
function buildPayload (input) {
  return {
    name: String(input.name || "").trim(),
    description: String(input.description || input.desc || "").trim(),
    techStack: Array.isArray(input.techStack) ? input.techStack.slice() : splitList(input.stack || input.formStack, /[,，、]+/),
    highlights: Array.isArray(input.highlights) ? input.highlights.slice() : splitList(input.highlightsText || input.formHighlights, /\n+/),
    status: input.status || "active",
    stars: Number(input.stars) || 0,
    repoUrl: String(input.repoUrl || "").trim(),
    demoUrl: String(input.demoUrl || "").trim(),
    // 默认 0，并把进度夹取在 0-100（与 progress() 的口径一致）
    progress: input.progress === undefined ? 0 : Math.min(100, Math.max(0, Number(input.progress) || 0))
  }
}

/**
 * 创建项目集逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.projects

  function view () {
    const items = sortProjects(store.getAll()).map(toItem)
    return {
      title: "项目集",
      items: items,
      count: items.length,
      activeCount: items.filter(function (i) { return i.status === "active" }).length
    }
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  function add (payload) {
    const input = payload || {}
    if (!String(input.name || "").trim()) return view()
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

  /** 百分比计算在 core，超上限夹取到 100、负数夹取到 0 */
  function progress (id, value) {
    const item = store.find(id)
    if (!item) return view()
    const n = Math.max(0, Number(value) || 0)
    store.update(id, { progress: Math.min(100, n) })
    return view()
  }

  return {
    view: view, find: find, add: add,
    update: update, remove: remove, progress: progress
  }
}

module.exports = { create: create }
