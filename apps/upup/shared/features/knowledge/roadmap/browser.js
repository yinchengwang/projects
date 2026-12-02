"use strict"
/**
 * knowledge/roadmap/browser.js —— 项目路线浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/plan/roadmap/index.js:29-165，
 * class 名逐字保留（kh-page / kh-chip / kh-list-row / kh-row-btn / kh-list-main /
 * kh-list-title / kh-list-sub / kh-form / kh-input / kh-textarea / kh-actions / kh-btn / stat-grid）。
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
 * @param {{store?: object, knowledgeStore?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store, knowledgeStore: options.knowledgeStore })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })

    page.appendChild(ui.pageHead({ eyebrow: "Reading Radar", title: "项目路线", sub: "学习项目的状态与优先级" }))
    page.appendChild(ui.statGrid([
      { label: "全部", value: String(vm.stats.total) },
      { label: "进行中", value: String(vm.stats.doing) },
      { label: "已完成", value: String(vm.stats.done) }
    ]))

    const filterChips = vm.statuses.map(function (s) {
      return ui.el("button", {
        class: "kh-chip" + (vm.filter === s.key ? " is-active" : ""),
        text: s.label,
        "data-color": s.color,
        onclick: function () { commit(core.filter(s.key)) }
      })
    })
    const rows = vm.list.map(function (p) {
      const button = ui.el("button", { class: "kh-list-row kh-row-btn" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: p.name }),
          ui.el("div", { class: "kh-list-sub", text: p.description })
        ]),
        ui.pill(p.statusLabel, "accent"),
        ui.pill(p.priorityLabel, "warn")
      ])
      button.addEventListener("click", function () { commit(core.open(p.id)) })
      return button
    })
    page.appendChild(ui.panel({
      title: "学习项目 · " + vm.list.length + " 个",
      children: [
        ui.el("div", { class: "kh-chips" }, filterChips),
        ui.el("div", { class: "kh-list" }, rows.length ? rows : [ui.empty("没有匹配的项目", "换个状态筛选或新增")]),
        ui.el("div", { class: "kh-actions" }, [
          ui.el("button", { class: "kh-btn primary", text: "新增项目", onclick: function () { commit(core.openAdd()) } })
        ])
      ]
    }))

    if (vm.current) {
      const c = vm.current
      const statusButtons = vm.statuses.map(function (s) {
        return ui.el("button", {
          class: "kh-chip" + (c.status === s.key ? " is-active" : ""), text: s.label,
          "data-status": s.key,
          onclick: function () { commit(core.changeStatus(s.key)) }
        })
      })
      const links = c.knowledgeLinks.map(function (n) { return ui.pill(n.name, "accent") })
      page.appendChild(ui.panel({
        title: c.name,
        children: [
          ui.el("p", { class: "reason", text: c.description }),
          ui.el("div", { class: "kh-chips" }, statusButtons),
          ui.el("div", { class: "kh-chips" }, links),
          ui.el("p", { class: "kh-list-sub", text: "创建 " + (c.createdAt || "—") + " · 更新 " + (c.updatedAt || "—") }),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "关闭", onclick: function () { commit(core.close()) } }),
            ui.el("button", {
              class: "kh-btn danger", text: "删除",
              onclick: function () {
                platform.showModal({ title: "删除项目", content: "确定删除这个学习项目？" }).then(function (res) {
                  if (!res || !res.confirm) return
                  commit(core.remove(c.id))
                })
              }
            })
          ])
        ]
      }))
    }

    if (vm.showAdd) {
      const name = ui.el("input", { class: "kh-input", placeholder: "项目名" })
      name.addEventListener("input", function (e) { core.setForm("name", e.target.value) })
      const desc = ui.el("textarea", { class: "kh-textarea", placeholder: "描述" })
      desc.addEventListener("input", function (e) { core.setForm("description", e.target.value) })
      const tags = ui.el("input", { class: "kh-input", placeholder: "标签（逗号分隔）" })
      tags.addEventListener("input", function (e) { core.setForm("tags", e.target.value) })
      const priorities = vm.priorities.map(function (p) {
        return ui.el("button", {
          class: "kh-chip" + (vm.form.priority === p.key ? " is-active" : ""), text: p.label,
          onclick: function () { commit(core.setForm("priority", p.key)) }
        })
      })
      page.appendChild(ui.panel({
        title: "新增学习项目",
        children: [
          ui.el("div", { class: "kh-form" }, [name, desc, tags]),
          ui.el("div", { class: "kh-chips" }, priorities),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "取消", onclick: function () { commit(core.closeAdd()) } }),
            ui.el("button", { class: "kh-btn primary", text: "保存", onclick: function () { commit(core.add()) } })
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
