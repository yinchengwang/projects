"use strict"
/**
 * todo/browser.js —— 待办浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/dashboard/index.js 的待办段落，
 * class 名逐字保留（wb-todos / wb-todo-row / wb-check / wb-priority / wb-actions），
 * 因此原有 wb-view.test.js 对页面的断言仍然有效。
 */

const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/**
 * 把待办功能挂到容器上。
 * @param {HTMLElement} container 挂载点
 * @param {{visible?: number, store?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store, visible: options.visible })
  let destroyed = false

  function notify () { if (options.onChanged) options.onChanged() }

  function refresh () {
    if (destroyed) return
    ui.clear(container)
    const vm = core.view()
    const children = []

    const rows = vm.items.map(function (item) {
      const toggle = ui.el("button", {
        class: "wb-check" + (item.done ? " is-done" : ""),
        "data-id": item.id,
        text: item.done ? "✓" : "○"
      })
      toggle.addEventListener("click", function () {
        core.toggle(item.id)
        platform.vibrateShort({ type: "light" })
        refresh()
        notify()
      })
      const priority = ui.el("button", {
        class: "wb-priority", "data-id": item.id,
        "data-priority": item.priorityKey, text: item.priorityLabel
      })
      priority.addEventListener("click", function () {
        core.cyclePriority(item.id)
        platform.showToast({ title: "优先级：" + core.view().items
          .filter(function (i) { return i.id === item.id })[0].priorityLabel, icon: "none" })
        refresh()
        notify()
      })
      return ui.el("div", { class: "wb-todo-row" }, [
        toggle,
        ui.el("span", { class: item.done ? "is-done" : "", text: item.title }),
        priority
      ])
    })

    if (!rows.length) rows.push(ui.empty("今天还没有待办", "添加一项小任务，开始今天的节奏。"))
    children.push(ui.el("div", { class: "wb-todos" }, rows))

    const actions = ui.el("div", { class: "wb-actions" }, [
      ui.el("button", {
        class: "btn primary", text: "添加待办",
        onclick: function () {
          platform.showModal({ title: "添加待办", editable: true, placeholderText: "要做什么？" })
            .then(function (res) {
              if (!res || !res.confirm) return
              const title = String(res.content || "").trim()
              if (!title) return
              core.add(title)
              core.setShowAll(true)
              refresh()
              notify()
            })
        }
      }),
      ui.el("button", {
        class: "btn", text: vm.showAll ? "收起" : "展开全部",
        onclick: function () {
          core.toggleAll()
          refresh()
          notify()
        }
      })
    ])
    children.push(actions)

    children.forEach(function (node) { container.appendChild(node) })
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; ui.clear(container) },
    core: core
  }
}

module.exports = { mount: mount }
