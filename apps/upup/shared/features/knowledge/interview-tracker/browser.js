"use strict"
/**
 * knowledge/interview-tracker/browser.js —— 面试追踪浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/interview/tracker/index.js:27-166，
 * class 名逐字保留（kh-page / kh-list-row / kh-row-btn / kh-list-main /
 * kh-list-title / kh-list-sub / kh-chip / kh-form / kh-input / kh-textarea /
 * kh-actions / kh-btn / empty / pill / reason）。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const platform = require("../../../platform.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })
    page.appendChild(ui.pageHead({ eyebrow: "Reading Radar", title: "面试追踪", sub: "公司状态流转与面试时间线" }))

    if (vm.current) {
      const c = vm.current
      const statusButtons = vm.statuses.map(function (s) {
        return ui.el("button", {
          class: "kh-chip" + (c.status === s.key ? " is-active" : ""), text: s.label,
          "data-status": s.key,
          onclick: function () { commit(core.changeStatus(s.key)) }
        })
      })
      const timeline = c.timeline.map(function (r) {
        return ui.el("div", { class: "kh-list-row" }, [
          ui.el("div", { class: "kh-list-main" }, [
            ui.el("div", { class: "kh-list-title", text: r.typeLabel + " · " + r.date }),
            ui.el("div", { class: "kh-list-sub", text: r.content })
          ])
        ])
      })
      page.appendChild(ui.panel({
        title: c.name + " · " + c.position,
        children: [
          ui.el("div", { class: "kh-chips" }, statusButtons),
          ui.el("p", { class: "reason", text: "薪资 " + (c.salary || "—") + " · " + (c.notes || "无备注") }),
          ui.el("div", { class: "kh-list" }, timeline.length ? timeline : [ui.empty("还没有面试记录", "点「记录一场」补上")]),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "关闭", onclick: function () { commit(core.closeDetail()) } }),
            ui.el("button", { class: "kh-btn", text: "记录一场", onclick: function () { commit(core.openRecord()) } }),
            ui.el("button", {
              class: "kh-btn danger", text: "删除",
              onclick: function () {
                platform.showModal({ title: "删除公司", content: "将同时删除该公司的全部面试记录" }).then(function (res) {
                  if (!res || !res.confirm) return
                  commit(core.remove(c.id))
                })
              }
            })
          ])
        ]
      }))
    } else {
      const rows = vm.list.map(function (c) {
        const button = ui.el("button", { class: "kh-list-row kh-row-btn" }, [
          ui.el("div", { class: "kh-list-main" }, [
            ui.el("div", { class: "kh-list-title", text: c.name + " · " + c.position }),
            ui.el("div", { class: "kh-list-sub", text: c.timelineCount + " 条记录 · " + c.updated })
          ]),
          ui.pill(c.status, "accent")
        ])
        button.addEventListener("click", function () { commit(core.open(c.id)) })
        return button
      })
      page.appendChild(ui.panel({
        title: "公司列表 · " + vm.list.length + " 家",
        children: [
          ui.el("div", { class: "kh-list" }, rows.length ? rows : [ui.empty("还没有投递记录", "添加第一家公司")]),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn primary", text: "添加公司", onclick: function () { commit(core.openAdd()) } })
          ])
        ]
      }))
    }

    if (vm.showAdd) {
      const fields = [
        { key: "name", label: "公司名" }, { key: "position", label: "岗位" },
        { key: "salary", label: "薪资范围" }, { key: "notes", label: "备注" }
      ]
      const inputs = fields.map(function (f) {
        const input = ui.el("input", { class: "kh-input", placeholder: f.label })
        input.addEventListener("input", function (e) { core.setForm(f.key, e.target.value) })
        return input
      })
      page.appendChild(ui.panel({
        title: "添加公司",
        children: [
          ui.el("div", { class: "kh-form" }, inputs),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "取消", onclick: function () { commit(core.closeAdd()) } }),
            ui.el("button", { class: "kh-btn primary", text: "保存", onclick: function () { commit(core.saveCompany()) } })
          ])
        ]
      }))
    }

    if (vm.showRecord) {
      const typeButtons = vm.recTypes.map(function (t) {
        return ui.el("button", {
          class: "kh-chip" + (vm.recForm.type === t.key ? " is-active" : ""), text: t.label,
          "data-type": t.key,
          onclick: function () { commit(core.setRecForm("type", t.key)) }
        })
      })
      const content = ui.el("textarea", { class: "kh-textarea", placeholder: "面试内容" })
      content.addEventListener("input", function (e) { core.setRecForm("content", e.target.value) })
      page.appendChild(ui.panel({
        title: "记录一场面试",
        children: [
          ui.el("div", { class: "kh-chips" }, typeButtons), content,
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "取消", onclick: function () { commit(core.closeRecord()) } }),
            ui.el("button", { class: "kh-btn primary", text: "保存记录", onclick: function () { commit(core.addRecord()) } })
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
