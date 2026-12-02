"use strict"
/**
 * knowledge/review/core.js —— 复习计划逻辑核（零 DOM）
 *
 * SM-2 排期直接调用 shared/knowledge/review.js 的
 * createReview / calculateNextReview / filterDue / isDue，不重新实现。
 * 数据来自 stores.reviews 列表域（addRecord/rateReview/getDue/getDone），
 * core 优先复用这些域方法；注入的 fake 提供同名方法即可。
 */

const khStores = require("../../../knowledge/stores.js")
const review = require("../../../knowledge/review.js")

/**
 * @param {{store?: object, reviewModule?: object, nowIso?: string, tab?: string}} [opts]
 * @returns {{view: Function, switchTab: Function, select: Function, reveal: Function,
 *            rate: Function, nextCard: Function, openAdd: Function, setForm: Function,
 *            saveCard: Function, remove: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.reviews
  const sm2 = options.reviewModule || review
  const nowIso = options.nowIso || new Date().toISOString()
  const state = {
    tab: options.tab || "due",
    revealed: false,
    selectedId: "",
    showAdd: false,
    form: { question: "", answer: "", domain: "算法" }
  }

  function toRow (r) {
    return {
      id: r.id,
      question: r.question,
      answer: r.answer,
      domain: r.domain,
      repetitions: r.repetitions,
      interval: r.interval,
      easiness: Math.round(r.easiness * 100) / 100,
      next: r.nextReviewDate ? String(r.nextReviewDate).slice(0, 10) : ""
    }
  }

  function view () {
    const all = store.getAll()
    const due = sm2.filterDue(all, nowIso)
    const done = all.filter(function (r) {
      return r.repetitions > 0 && new Date(r.nextReviewDate).getTime() > new Date(nowIso).getTime()
    })
    let list = all
    if (state.tab === "due") list = due
    else if (state.tab === "done") list = done
    const rows = list.map(toRow)
    const current = state.selectedId
      ? rows.filter(function (r) { return r.id === state.selectedId })[0] || null
      : rows[0] || null
    return {
      tab: state.tab,
      list: rows,
      current: current,
      revealed: state.revealed,
      qualities: [0, 1, 2, 3, 4, 5].map(function (q) { return q }),
      stats: { due: due.length, all: all.length, done: done.length },
      showAdd: state.showAdd,
      form: Object.assign({}, state.form)
    }
  }

  function switchTab (tab) { state.tab = String(tab || "due"); state.selectedId = ""; state.revealed = false; return view() }
  function select (id) { state.selectedId = String(id || ""); state.revealed = false; return view() }
  function reveal () { state.revealed = true; return view() }
  function nextCard () {
    const rows = view().list
    if (!rows.length) return view()
    const idx = rows.findIndex(function (r) { return r.id === (state.selectedId || rows[0].id) })
    state.selectedId = rows[(idx + 1) % rows.length].id
    state.revealed = false
    return view()
  }

  function rate (quality) {
    const id = state.selectedId || view().list[0] && view().list[0].id
    if (!id) return view()
    const rec = store.find(id)
    if (!rec) return view()
    const next = sm2.calculateNextReview(rec, Number(quality))
    if (store.rateReview) store.rateReview(id, Number(quality))
    else store.update(id, next)
    state.revealed = false
    return view()
  }

  function openAdd () {
    state.showAdd = true
    state.form = { question: "", answer: "", domain: "算法" }
    return view()
  }
  function setForm (field, value) { state.form[field] = value; return view() }
  function closeAdd () { state.showAdd = false; return view() }

  function saveCard () {
    const f = state.form
    if (!String(f.question || "").trim() || !String(f.answer || "").trim()) return view()
    const input = {
      question: String(f.question).trim(),
      answer: String(f.answer).trim(),
      domain: String(f.domain || "通用")
    }
    let added
    if (store.addRecord) added = store.addRecord(input)
    else {
      added = sm2.createReview(input)
      store.add(added)
    }
    state.addedId = added && added.id
    state.showAdd = false
    state.tab = "due"
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  return {
    view: view, switchTab: switchTab, select: select, reveal: reveal, rate: rate,
    nextCard: nextCard, openAdd: openAdd, setForm: setForm, closeAdd: closeAdd,
    saveCard: saveCard, remove: remove, find: function (id) { return store.find(id) }, state: state
  }
}

module.exports = { create: create }
