"use strict"
/**
 * knowledge/five-year/core.js —— 五年计划逻辑核（零 DOM）
 *
 * 数据来自 shared/knowledge/stores.js 的 fiveYearPlan 自定义对象域
 * （getDay/toggleCheck/toggleLearning/setDay/deleteDay/getStreak/getTotalDays/getMonthPct），
 * 年份配置与核心项目来自 seed-data.js。
 */

const khStores = require("../../../knowledge/stores.js")
const seedData = require("../../../knowledge/seed-data.js")
const khc = require("../../../knowledge/kh-constants.js")
const dateUtil = require("../../../core/date.js")

const WEEK = ["日", "一", "二", "三", "四", "五", "六"]

/**
 * @param {{store?: object, seedData?: object, year?: number, month?: number, today?: string}} [opts]
 * @returns {{view: Function, shiftYear: Function, shiftMonth: Function, quickCheck: Function,
 *            openDay: Function, closeEdit: Function, setNote: Function, toggleLearning: Function,
 *            saveDay: Function, deleteDay: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.fiveYearPlan
  const seed = options.seedData || seedData
  const state = {
    year: options.year || new Date().getFullYear(),
    month: options.month || new Date().getMonth() + 1,
    current: null,
    showEdit: false,
    editForm: { note: "", hasLearning: false }
  }
  const today = options.today || dateUtil.todayStr()

  function config () {
    if (seed.getYearConfig) return seed.getYearConfig(state.year)
    return seed.FIVE_YEAR_CONFIG && seed.FIVE_YEAR_CONFIG[state.year] || null
  }

  function view () {
    const cfg = config()
    const habits = cfg ? cfg.habits : []
    const first = new Date(state.year, state.month - 1, 1)
    const daysInMonth = new Date(state.year, state.month, 0).getDate()
    const lead = first.getDay()
    const cells = []
    for (let i = 0; i < lead; i++) cells.push(null)
    for (let d = 1; d <= daysInMonth; d++) {
      const checks = store.getDay(state.year, state.month, d)
      const done = checks ? Object.keys(checks.checks || {}).filter(function (k) { return checks.checks[k] }).length : 0
      const total = habits.length
      cells.push({
        day: d,
        done: done,
        total: total,
        ratio: total ? done / total : 0,
        fillPct: total ? Math.round(done / total * 100) : 0,
        hasLearning: checks ? !!checks.hasLearning : false,
        isToday: dateUtil.formatYMD(new Date(state.year, state.month - 1, d)) === today
      })
    }
    while (cells.length % 7 !== 0) cells.push(null)
    const days = []
    for (let i = 0; i < cells.length; i += 7) days.push(cells.slice(i, i + 7))

    return {
      year: state.year,
      month: state.month,
      years: khc.FIVE_YEAR_YEARS.slice(),
      weeks: WEEK.slice(),
      days: days,
      config: cfg,
      habits: habits,
      streak: store.getStreak(),
      totalDays: store.getTotalDays(),
      monthPct: store.getMonthPct(state.year, state.month),
      current: state.current,
      showEdit: state.showEdit,
      editForm: Object.assign({}, state.editForm),
      projects: (seed.CORE_PROJECTS || []).filter(function (p) { return p.year === state.year })
    }
  }

  function shiftYear (delta) { state.year += Number(delta); state.showEdit = false; return view() }
  function shiftMonth (delta) {
    let m = state.month + Number(delta)
    let y = state.year
    if (m < 1) { m = 12; y -= 1 }
    if (m > 12) { m = 1; y += 1 }
    state.month = m; state.year = y; state.showEdit = false
    return view()
  }

  function quickCheck (habit) {
    const d = Number(today.slice(8, 10))
    store.toggleCheck(state.year, state.month, d, habit)
    store.toggleLearning(state.year, state.month, d)
    return view()
  }

  function openDay (day) {
    const checks = store.getDay(state.year, state.month, Number(day))
    state.current = Number(day)
    state.showEdit = true
    state.editForm = {
      note: checks ? checks.note || "" : "",
      hasLearning: checks ? !!checks.hasLearning : false
    }
    return view()
  }
  function closeEdit () { state.showEdit = false; state.current = null; return view() }
  function setNote (note) { state.editForm.note = String(note || ""); return view() }
  function toggleLearning () {
    store.toggleLearning(state.year, state.month, state.current)
    const checks = store.getDay(state.year, state.month, state.current)
    state.editForm.hasLearning = checks ? !!checks.hasLearning : false
    return view()
  }
  function saveDay () {
    store.setDay(state.year, state.month, state.current, { note: state.editForm.note })
    state.showEdit = false; state.current = null
    return view()
  }
  function deleteDay () {
    store.deleteDay(state.year, state.month, state.current)
    state.showEdit = false; state.current = null
    return view()
  }

  return {
    view: view, shiftYear: shiftYear, shiftMonth: shiftMonth, quickCheck: quickCheck,
    openDay: openDay, closeEdit: closeEdit, setNote: setNote, toggleLearning: toggleLearning,
    saveDay: saveDay, deleteDay: deleteDay, state: state
  }
}

module.exports = { create: create }
