"use strict"
/**
 * 五年计划 —— 年份切换 / 月历网格 / 习惯打卡 / 连续天数
 *
 * 月历是纯 DOM 网格（非 canvas），原版即可直接复刻。
 */

const { withTheme } = require("../../../../../shared/core/with-theme.js")
const stores = require("../../../../../shared/knowledge/stores.js")
const date = require("../../../../../shared/core/date.js")
const seedData = require("../../../../../shared/knowledge/seed-data.js")
const ui = require("../../../../../shared/ui.js")
const platform = require("../../../../../shared/platform.js")
const syncTheme = require("../../../theme-bridge.js").syncTheme
const fiveYearFeature = require("../../../../../shared/features/knowledge/five-year/browser.js")

const WEEK = ["日", "一", "二", "三", "四", "五", "六"]

module.exports = withTheme({
  data: {
    title: "五年计划",
    years: seedData.ALL_YEARS,
    year: seedData.ALL_YEARS[0],
    month: 1,
    weeks: WEEK,
    days: [],
    habits: [],
    config: null,
    streak: 0,
    totalDays: 0,
    monthPct: 0,
    current: null,
    showEdit: false,
    editForm: { note: "", hasLearning: false },
    projects: []
  },

  render: function (state) {
    // 月历与打卡由 five-year 功能类接管；页面只留容器节点。
    return ui.el("div", { class: "kh-page" }, [
      ui.el("div", { class: "kh-page-section", id: "kh-five-year" })
    ])
  },

  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#kh-five-year")
  },

  __assignData: function (patch) {
    const self = this
    Object.keys(patch || {}).forEach(function (key) {
      self.data[key] = patch[key]
      if (self.state) self.state[key] = patch[key]
    })
  },

  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    this.__assignData({
      year: vm.year, month: vm.month, years: vm.years, weeks: vm.weeks,
      days: vm.days, config: vm.config, habits: vm.habits,
      streak: vm.streak, totalDays: vm.totalDays, monthPct: vm.monthPct,
      current: vm.current, showEdit: vm.showEdit, editForm: vm.editForm,
      projects: vm.projects
    })
  },

  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = fiveYearFeature.mount(box, {
      store: stores.fiveYearPlan,
      seedData: seedData,
      year: this.data.year,
      month: this.data.month,
      onChanged: function () { /* 快照由薄包装或下轮 refresh 同步 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === "function") f.unmount()
    })
    this.features = []
  },

  onMount: function (rootElement) {
    this.rootElement = rootElement || this.rootElement
    if (this.data.month === 1 && !this.__monthInit) {
      const now = new Date()
      this.setData({ year: now.getFullYear(), month: now.getMonth() + 1 })
    }
    this.__monthInit = true
    this.refresh()
    syncTheme(this)

    const originalSetData = this.setData
    if (this.__wrappedOriginalSetData !== originalSetData && this.__wrappedSetData !== originalSetData) {
      const self = this
      let remounting = false
      this.setData = function (patch) {
        originalSetData.call(self, patch)
        if (remounting) return
        if (self.features && self.features.length) {
          remounting = true
          try {
            self.__unmountFeatures()
            self.__mountFeatures(self.rootElement)
          } finally {
            remounting = false
          }
        }
      }
      this.__wrappedSetData = this.setData
      this.__wrappedOriginalSetData = originalSetData
    }
    this.__mountFeatures(this.rootElement)
  },

  onUnmount: function () {
    this.__unmountFeatures()
  },

  /** 当日编辑面板 */
  renderDayEditor: function (state) {
    const form = state.editForm || { note: "", hasLearning: false }
    const note = ui.el("textarea", { class: "kh-textarea", placeholder: "今天学了什么" })
    note.value = form.note || ""
    note.addEventListener("input", function (event) {
      this.onEditInput({ detail: { value: event.target.value } })
    }.bind(this))

    const actions = [
      ui.el("button", { class: "kh-btn", text: "关闭", onclick: function () { this.onCloseEdit() }.bind(this) }),
      ui.el("button", { class: "kh-btn", text: form.hasLearning ? "取消学习标记" : "标记为学习", onclick: function () { this.onToggleLearning() }.bind(this) }),
      ui.el("button", { class: "kh-btn primary", text: "保存", onclick: function () { this.onSaveDay() }.bind(this) }),
      ui.el("button", { class: "kh-btn danger", text: "删除当天", onclick: function () { this.onDeleteDay() }.bind(this) })
    ]

    return ui.panel({
      title: state.month + " 月 " + state.current + " 日",
      children: [note, ui.el("div", { class: "kh-actions" }, actions)]
    })
  },

  onLoad () {
    const now = new Date()
    this.setData({ year: now.getFullYear(), month: now.getMonth() + 1 })
    this.__monthInit = true
    this.refresh()
  },

  onShow () {
    this.refresh()
  },

  refresh () {
    const year = this.data.year
    const month = this.data.month
    const config = seedData.getYearConfig(year)

    // 生成月历网格（补齐前后空位）
    const first = new Date(year, month - 1, 1)
    const daysInMonth = new Date(year, month, 0).getDate()
    const lead = first.getDay()
    const cells = []
    for (let i = 0; i < lead; i++) cells.push(null)
    for (let d = 1; d <= daysInMonth; d++) {
      const checks = stores.fiveYearPlan.getDay(year, month, d)
      const done = checks ? Object.keys(checks.checks || {}).filter(function (k) { return checks.checks[k] }).length : 0
      const total = config ? config.habits.length : 0
      cells.push({
        day: d,
        done: done,
        total: total,
        ratio: total ? done / total : 0,
        fillPct: total ? Math.round(done / total * 100) : 0,
        hasLearning: checks ? !!checks.hasLearning : false,
        isToday: date.formatYMD(new Date(year, month - 1, d)) === date.todayStr()
      })
    }
    while (cells.length % 7 !== 0) cells.push(null)

    const days = []
    for (let i = 0; i < cells.length; i += 7) days.push(cells.slice(i, i + 7))

    this.setData({
      days: days,
      config: config,
      habits: config ? config.habits : [],
      streak: stores.fiveYearPlan.getStreak(),
      totalDays: stores.fiveYearPlan.getTotalDays(),
      monthPct: stores.fiveYearPlan.getMonthPct(year, month),
      projects: seedData.CORE_PROJECTS.filter(function (p) { return p.year === year })
    })
  },

  onShiftYear (e) {
    const delta = Number(e.currentTarget.dataset.delta)
    this.setData({ year: this.data.year + delta })
    this.refresh()
  },

  onShiftMonth (e) {
    const delta = Number(e.currentTarget.dataset.delta)
    let m = this.data.month + delta
    let y = this.data.year
    if (m < 1) { m = 12; y -= 1 }
    if (m > 12) { m = 1; y += 1 }
    this.setData({ month: m, year: y })
    this.refresh()
  },

  /** 今日快速打卡 */
  onQuickCheck (e) {
    const ds = e.currentTarget.dataset
    const now = new Date()
    stores.fiveYearPlan.toggleCheck(this.data.year, this.data.month, now.getDate(), ds.habit)
    stores.fiveYearPlan.toggleLearning(this.data.year, this.data.month, now.getDate())
    this.refresh()
  },

  onOpenDay (e) {
    const day = Number(e.currentTarget.dataset.day)
    const checks = stores.fiveYearPlan.getDay(this.data.year, this.data.month, day)
    this.setData({
      current: day,
      showEdit: true,
      editForm: {
        note: checks ? checks.note : "",
        hasLearning: checks ? !!checks.hasLearning : false
      }
    })
  },

  onCloseEdit () {
    this.setData({ showEdit: false, current: null })
  },

  onEditInput (e) {
    this.setData({ "editForm.note": e.detail.value })
  },

  onToggleLearning () {
    stores.fiveYearPlan.toggleLearning(this.data.year, this.data.month, this.data.current)
    const checks = stores.fiveYearPlan.getDay(this.data.year, this.data.month, this.data.current)
    this.setData({ "editForm.hasLearning": checks ? !!checks.hasLearning : false })
  },

  onSaveDay () {
    stores.fiveYearPlan.setDay(this.data.year, this.data.month, this.data.current, {
      note: this.data.editForm.note
    })
    this.setData({ showEdit: false, current: null })
    this.refresh()
  },

  onDeleteDay () {
    stores.fiveYearPlan.deleteDay(this.data.year, this.data.month, this.data.current)
    this.setData({ showEdit: false, current: null })
    this.refresh()
  },

  onShareAppMessage () {
    return { title: "Reading Radar · 五年计划", path: "/knowledge/pages/plan/five-year/index" }
  }
})
