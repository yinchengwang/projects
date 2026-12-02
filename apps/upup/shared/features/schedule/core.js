"use strict"
/**
 * schedule/core.js —— 日程逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 schedule 域，可注入测试替身。
 * 日期分组用 shared/core/date.js（humanDay / todayStr），不自己拼字符串。
 */

const stores = require("../../workbench/stores.js")
const dateUtil = require("../../core/date.js")

/** 纯数据 → 视图条目；每次造新对象 */
function toItem (e) {
  const start = String(e.startAt || "")
  const datePart = start.slice(0, 10)
  const timePart = start.length >= 16 ? start.slice(11, 16) : ""
  return {
    id: e.id,
    title: e.title,
    startAt: start,
    date: datePart,
    done: !!e.done,
    dateLabel: dateUtil.humanDay(datePart),
    timeLabel: timePart,
    location: e.location || "",
    note: e.note || "",
    reminder: !!e.reminder,
    isToday: datePart === dateUtil.todayStr()
  }
}

/** 未完成在前，其次按开始时间升序（同 schedule/index.js:64-67） */
function sortEvents (list) {
  return list.slice().sort(function (a, b) {
    if (!!a.done !== !!b.done) return a.done ? 1 : -1
    return String(a.startAt || "").localeCompare(String(b.startAt || ""))
  })
}

/**
 * 创建日程逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.schedule

  function view () {
    const items = sortEvents(store.getAll()).map(toItem)
    return {
      title: "日程",
      items: items,
      count: items.length,
      todayCount: items.filter(function (i) { return i.isToday && !i.done }).length,
      openCount: items.filter(function (i) { return !i.done }).length
    }
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  /** 按日期分组：键来自数据里的 startAt 日期段，标签用 date.js */
  function byDate () {
    const groups = {}
    const order = []
    // 分组顺序只由日期键决定，不受单个事件的 done 状态影响；组内仍按开始时间升序
    store.getAll().sort(function (a, b) {
      const da = String(a.startAt || "").slice(0, 10)
      const db = String(b.startAt || "").slice(0, 10)
      if (da !== db) return da.localeCompare(db)
      return String(a.startAt || "").localeCompare(String(b.startAt || ""))
    }).forEach(function (e) {
      const date = String(e.startAt || "").slice(0, 10)
      if (!groups[date]) {
        groups[date] = { date: date, dateLabel: dateUtil.humanDay(date), items: [] }
        order.push(date)
      }
      groups[date].items.push(toItem(e))
    })
    return order.map(function (date) { return groups[date] })
  }

  function add (payload) {
    const input = payload || {}
    const title = String(input.title || "").trim()
    if (!title) return view()
    const date = input.date || dateUtil.todayStr()
    const time = input.time || "00:00"
    store.add({
      title: title,
      startAt: date + "T" + time + ":00",
      location: String(input.location || "").trim(),
      note: String(input.note || "").trim(),
      reminder: input.reminder === undefined ? true : !!input.reminder,
      done: false
    })
    return view()
  }

  function update (id, patch) {
    const input = patch || {}
    const item = store.find(id)
    if (!item) return view()
    const merged = Object.assign({}, item, input)
    const next = Object.assign({}, input)
    if (input.date || input.time) next.startAt = (input.date || merged.startAt.slice(0, 10)) + "T" + (input.time || merged.startAt.slice(11, 16)) + ":00"
    store.update(id, next)
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  function toggle (id) {
    const item = store.find(id)
    if (item) store.update(id, { done: !item.done })
    return view()
  }

  return {
    view: view, find: find, byDate: byDate,
    add: add, update: update, remove: remove, toggle: toggle
  }
}

module.exports = { create: create }
