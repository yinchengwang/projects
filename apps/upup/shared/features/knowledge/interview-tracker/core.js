"use strict"
/**
 * knowledge/interview-tracker/core.js —— 面试追踪逻辑核（零 DOM）
 *
 * 数据来自 stores.interviews 列表域（addCompany/updateStatus/addInterviewRecord），
 * 状态机与标签来自 kh-constants 的 INTERVIEW_STATUSES / INTERVIEW_TYPES。
 */

const khStores = require("../../../knowledge/stores.js")
const khc = require("../../../knowledge/kh-constants.js")
const dateUtil = require("../../../core/date.js")

/**
 * @param {{store?: object}} [opts]
 * @returns {{view: Function, open: Function, close: Function, changeStatus: Function,
 *            setForm: Function, saveCompany: Function, openRecord: Function,
 *            setRecForm: Function, addRecord: Function, remove: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.interviews
  const state = {
    currentId: "",
    showAdd: false,
    showRecord: false,
    form: { name: "", position: "", salary: "", notes: "" },
    recForm: { type: "一面", content: "" }
  }

  function detail (c) {
    const meta = khc.interviewStatus(c.status)
    const timeline = (c.timeline || []).slice().reverse().map(function (r) {
      const t = khc.INTERVIEW_TYPES.filter(function (x) { return x.key === r.type })[0]
      return { id: r.id, type: r.type, typeLabel: t ? t.label : r.type, content: r.content, date: r.date }
    })
    return {
      id: c.id, name: c.name, position: c.position, status: c.status,
      statusColor: meta.color, progress: meta.progress,
      salary: c.salary, notes: c.notes, timeline: timeline
    }
  }

  function view () {
    const all = store.getAll()
    const list = all.map(function (c) {
      const meta = khc.interviewStatus(c.status)
      return {
        id: c.id, name: c.name, position: c.position, status: c.status,
        statusColor: meta.color, progress: meta.progress,
        salary: c.salary, notes: c.notes,
        timelineCount: (c.timeline || []).length,
        updated: dateUtil.formatRelative(c.createdAt)
      }
    })
    const kept = state.currentId ? store.find(state.currentId) : null
    return {
      list: list,
      statuses: khc.INTERVIEW_STATUSES.map(function (s) { return { key: s.key, label: s.label, color: s.color, progress: s.progress } }),
      recTypes: khc.INTERVIEW_TYPES.map(function (t) { return { key: t.key, label: t.label } }),
      stats: { total: all.length, active: all.filter(function (c) { return c.status !== "offer" && c.status !== "拒绝" }).length },
      current: kept ? detail(kept) : null,
      showAdd: state.showAdd,
      showRecord: state.showRecord,
      form: Object.assign({}, state.form),
      recForm: Object.assign({}, state.recForm)
    }
  }

  function open (id) { state.currentId = String(id || ""); state.showRecord = false; return view() }
  function closeDetail () { state.currentId = ""; state.showRecord = false; return view() }
  function changeStatus (status) {
    if (!state.currentId) return view()
    if (store.updateStatus) store.updateStatus(state.currentId, status)
    else store.update(state.currentId, { status: status })
    return view()
  }

  function openAdd () {
    state.showAdd = true
    state.form = { name: "", position: "", salary: "", notes: "" }
    return view()
  }
  function closeAdd () { state.showAdd = false; return view() }
  function setForm (field, value) { state.form[field] = value; return view() }
  function saveCompany () {
    const f = state.form
    if (!String(f.name || "").trim()) return view()
    const payload = {
      name: String(f.name).trim(), position: String(f.position || "").trim(),
      salary: String(f.salary || "").trim(), notes: String(f.notes || "").trim(), status: "投递"
    }
    if (store.addCompany) store.addCompany(payload)
    else store.add(payload)
    state.showAdd = false
    return view()
  }

  function openRecord () {
    state.showRecord = true
    state.recForm = { type: "一面", content: "" }
    return view()
  }
  function closeRecord () { state.showRecord = false; return view() }
  function setRecForm (field, value) { state.recForm[field] = value; return view() }

  function addRecord (type, content) {
    if (!state.currentId) return view()
    const payload = {
      type: type || state.recForm.type || "一面",
      content: String(content == null ? state.recForm.content : content).trim(),
      date: dateUtil.todayStr()
    }
    if (!payload.content) return view()
    if (store.addInterviewRecord) store.addInterviewRecord(state.currentId, payload)
    else {
      const c = store.find(state.currentId)
      store.update(state.currentId, { timeline: (c.timeline || []).concat([payload]) })
    }
    state.showRecord = false
    return view()
  }

  function remove (id) {
    if (!id) id = state.currentId
    if (!id) return view()
    store.remove(id)
    if (state.currentId === id) state.currentId = ""
    return view()
  }

  return {
    view: view, open: open, closeDetail: closeDetail, changeStatus: changeStatus,
    openAdd: openAdd, closeAdd: closeAdd, setForm: setForm, saveCompany: saveCompany,
    openRecord: openRecord, closeRecord: closeRecord, setRecForm: setRecForm,
    addRecord: addRecord, remove: remove, state: state
  }
}

module.exports = { create: create }
