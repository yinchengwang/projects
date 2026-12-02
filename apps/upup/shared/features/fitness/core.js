"use strict"
/**
 * fitness/core.js —— 健身逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 fitness 域，可注入测试替身。
 * 本周统计用 shared/core/date.js 的 weekRange（同 fitness/index.js:73-84）。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const dateUtil = require("../../core/date.js")
const fmt = require("../../core/format.js")

/** 纯数据 → 视图条目；每次造新对象 */
function toItem (r) {
  const type = constants.fitnessType(r.type)
  return {
    id: r.id,
    name: r.name,
    date: r.date,
    dateLabel: dateUtil.humanDay(r.date),
    typeLabel: type.label,
    duration: fmt.duration(Number(r.durationMin) || 0),
    calories: Number(r.calories) || 0,
    notes: r.notes || ""
  }
}

/** 日期倒序，同日按创建时间倒序（同 fitness/index.js:68-71） */
function sortRecords (list) {
  return list.slice().sort(function (a, b) {
    if (a.date !== b.date) return a.date < b.date ? 1 : -1
    return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
  })
}

/** 本周汇总：次数 / 时长 / 消耗（源页面 refresh） */
function weeklyStats (list, base) {
  const week = dateUtil.weekRange(base)
  const stats = { weekCount: 0, weekMinutes: 0, weekCalories: 0 }
  list.forEach(function (r) {
    if (r.date >= week.start && r.date <= week.end) {
      stats.weekCount += 1
      stats.weekMinutes += Number(r.durationMin) || 0
      stats.weekCalories += Number(r.calories) || 0
    }
  })
  return stats
}

/**
 * 创建健身逻辑核。
 * @param {{store?: object, today?: function}} [opts] today 可注入，便于测试注入基准日期
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.fitness
  const today = options.today || dateUtil.todayStr

  function view () {
    const list = store.getAll()
    const items = sortRecords(list).map(toItem)
    return Object.assign({
      title: "健身",
      items: items,
      count: items.length
    }, weeklyStats(list, today()))
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  /** 只返回本周次数（简报动作 weeklyCount） */
  function weeklyCount () { return weeklyStats(store.getAll(), today()).weekCount }

  function add (payload) {
    const input = payload || {}
    const name = String(input.name || "").trim()
    const duration = Number(input.durationMin) || 0
    if (!name || duration <= 0) return view()
    store.add({
      date: input.date || today(),
      type: input.type || "cardio",
      name: name,
      durationMin: duration,
      calories: Number(input.calories) || 0,
      notes: String(input.notes || "").trim()
    })
    return view()
  }

  function remove (id) { store.remove(id); return view() }

  return {
    view: view, find: find, weeklyCount: weeklyCount,
    add: add, remove: remove
  }
}

module.exports = { create: create }
