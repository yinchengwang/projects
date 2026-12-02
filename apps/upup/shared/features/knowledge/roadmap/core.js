"use strict"
/**
 * knowledge/roadmap/core.js —— 项目路线逻辑核（零 DOM）
 *
 * 数据来自 stores.studyProjects（学习项目，不是 PWB 的 portfolio projects），
 * 状态/优先级标签来自 kh-constants 的 PROJECT_STATUSES / PROJECT_PRIORITIES。
 */

const khStores = require("../../../knowledge/stores.js")
const khc = require("../../../knowledge/kh-constants.js")

/**
 * @param {{store?: object, knowledgeStore?: object}} [opts]
 * @returns {{view: Function, filter: Function, open: Function, close: Function,
 *            changeStatus: Function, add: Function, remove: Function, setForm: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.studyProjects
  const knowledgeStore = options.knowledgeStore || khStores.knowledge
  const state = { filter: "", currentId: "", showAdd: false, form: {} }

  function detail (p) {
    const st = khc.projectStatus(p.status)
    const pr = khc.projectPriority(p.priority)
    const nodes = knowledgeStore.getAll()
    return {
      id: p.id,
      name: p.name,
      description: p.description,
      status: p.status,
      statusLabel: st.label,
      statusColor: st.color,
      priority: p.priority,
      priorityLabel: pr.label,
      priorityColor: pr.color,
      tags: (p.tags || []).slice(),
      knowledgeLinks: (p.knowledgeLinks || []).map(function (kid) {
        const n = nodes.filter(function (x) { return x.id === kid })[0]
        return { id: kid, name: n ? n.name : kid }
      }),
      createdAt: p.createdAt ? String(p.createdAt).slice(0, 10) : "",
      updatedAt: p.updatedAt ? String(p.updatedAt).slice(0, 10) : ""
    }
  }

  function view () {
    const all = store.getAll()
    const list = (state.filter ? all.filter(function (p) { return p.status === state.filter }) : all).map(detail)
    const kept = state.currentId ? store.find(state.currentId) : null
    return {
      list: list,
      statuses: khc.PROJECT_STATUSES.map(function (s) { return { key: s.key, label: s.label, color: s.color } }),
      priorities: khc.PROJECT_PRIORITIES.map(function (p) { return { key: p.key, label: p.label, color: p.color } }),
      filter: state.filter,
      stats: {
        total: all.length,
        doing: all.filter(function (p) { return p.status === "进行中" }).length,
        done: all.filter(function (p) { return p.status === "已完成" }).length
      },
      current: kept ? detail(kept) : null,
      showAdd: state.showAdd,
      form: Object.assign({}, state.form)
    }
  }

  function filter (status) { state.filter = state.filter === status ? "" : String(status || ""); return view() }
  function open (id) { state.currentId = String(id || ""); return view() }
  function close () { state.currentId = ""; return view() }

  function changeStatus (status) {
    if (!state.currentId) return view()
    const patch = { status: String(status || "") }
    if (store.updateProject) store.updateProject(state.currentId, patch)
    else store.update(state.currentId, patch)
    state.filter = ""
    return view()
  }

  function openAdd () {
    state.showAdd = true
    state.form = { name: "", description: "", status: "规划中", priority: "中", tags: "" }
    return view()
  }
  function closeAdd () { state.showAdd = false; return view() }
  function setForm (field, value) { state.form[field] = value; return view() }

  function add () {
    const f = state.form
    if (!String(f.name || "").trim()) return view()
    const payload = {
      name: String(f.name).trim(),
      description: String(f.description || "").trim(),
      status: f.status || "规划中",
      priority: f.priority || "中",
      tags: String(f.tags || "").split(",").map(function (t) { return t.trim() }).filter(Boolean)
    }
    if (store.addProject) store.addProject(payload)
    else store.add(payload)
    state.showAdd = false
    return view()
  }

  function remove (id) {
    store.remove(id)
    if (state.currentId === id) state.currentId = ""
    return view()
  }

  return {
    view: view, filter: filter, open: open, close: close, changeStatus: changeStatus,
    openAdd: openAdd, closeAdd: closeAdd, setForm: setForm, add: add, remove: remove, state: state
  }
}

module.exports = { create: create }
