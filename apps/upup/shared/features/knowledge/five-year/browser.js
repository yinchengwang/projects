"use strict"
/**
 * knowledge/five-year/browser.js —— 五年计划浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/plan/five-year/index.js:37-137，
 * class 名逐字保留（kh-page / kh-week-head / kh-week-cell / kh-week-row /
 * kh-day-cell / is-today / has-learning / is-blank / kh-chip / kh-form / kh-actions / kh-btn）。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store?: object, seedData?: object, year?: number, month?: number, today?: string,
 *          onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({
    store: options.store, seedData: options.seedData,
    year: options.year, month: options.month, today: options.today
  })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })

    page.appendChild(ui.pageHead({
      eyebrow: "Reading Radar", title: "五年计划", sub: vm.year + " 年 · " + vm.month + " 月"
    }))
    page.appendChild(ui.statGrid([
      { label: "连续打卡", value: String(vm.streak) },
      { label: "本月完成度", value: vm.monthPct + "%" },
      { label: "累计打卡天", value: String(vm.totalDays) }
    ]))

    const config = vm.config || { theme: "", core: "", habits: [] }
    const shiftYear = [
      ui.el("button", { class: "kh-btn", text: "上一年", onclick: function () { commit(core.shiftYear(-1)) } }),
      ui.el("button", { class: "kh-btn", text: "下一年", onclick: function () { commit(core.shiftYear(1)) } })
    ]
    const shiftMonth = [
      ui.el("button", { class: "kh-btn", text: "上月", onclick: function () { commit(core.shiftMonth(-1)) } }),
      ui.el("button", { class: "kh-btn", text: "下月", onclick: function () { commit(core.shiftMonth(1)) } })
    ]
    const habitButtons = vm.habits.map(function (h) {
      return ui.el("button", {
        class: "kh-chip", text: h.icon + " " + h.label,
        onclick: function () { commit(core.quickCheck(h.id)) }
      })
    })
    page.appendChild(ui.panel({
      title: vm.year + " · " + (config.theme || ""),
      children: [
        ui.el("p", { class: "reason", text: config.core || "" }),
        ui.el("div", { class: "kh-actions" }, shiftYear),
        ui.el("div", { class: "kh-actions" }, shiftMonth),
        ui.el("div", { class: "kh-chips" }, habitButtons)
      ]
    }))

    const weekHead = vm.weeks.map(function (w) { return ui.el("span", { class: "kh-week-cell", text: w }) })
    const calendarChildren = [ui.el("div", { class: "kh-week-head" }, weekHead)]
    vm.days.forEach(function (row) {
      calendarChildren.push(ui.el("div", { class: "kh-week-row" }, row.map(function (cell) {
        if (!cell) return ui.el("span", { class: "kh-day-cell is-blank" })
        const button = ui.el("button", {
          class: "kh-day-cell" + (cell.isToday ? " is-today" : "") + (cell.hasLearning ? " has-learning" : ""),
          text: String(cell.day)
        })
        button.addEventListener("click", function () { commit(core.openDay(cell.day)) })
        return button
      })))
    })
    page.appendChild(ui.panel({ title: "月历", children: calendarChildren }))

    const projectRows = vm.projects.map(function (p) {
      return ui.el("div", { class: "kh-list-row" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: p.name }),
          ui.el("div", { class: "kh-list-sub", text: p.desc })
        ])
      ])
    })
    page.appendChild(ui.panel({
      title: vm.year + " 核心项目",
      children: projectRows.length ? projectRows : [ui.empty("这一年没有配置项目", "去 seed-data.js 补一条")]
    }))

    if (vm.showEdit) {
      const note = ui.el("textarea", { class: "kh-textarea", placeholder: "今天学了什么" })
      note.value = vm.editForm.note
      note.addEventListener("input", function (e) { commit(core.setNote(e.target.value)) })
      page.appendChild(ui.panel({
        title: vm.month + " 月 " + vm.current + " 日",
        children: [
          note,
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "关闭", onclick: function () { commit(core.closeEdit()) } }),
            ui.el("button", {
              class: "kh-btn",
              text: vm.editForm.hasLearning ? "取消学习标记" : "标记为学习",
              onclick: function () { commit(core.toggleLearning()) }
            }),
            ui.el("button", { class: "kh-btn primary", text: "保存", onclick: function () { commit(core.saveDay()) } }),
            ui.el("button", { class: "kh-btn danger", text: "删除当天", onclick: function () { commit(core.deleteDay()) } })
          ])
        ]
      }))
    }

    container.appendChild(page)
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
