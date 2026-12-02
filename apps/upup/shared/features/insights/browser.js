"use strict"
/**
 * insights/browser.js —— 闪念浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/insights/index.js:30-63，
 * class 名逐字沿用源页面专用卡：wb-quick-add / wb-input / wb-insight-list /
 * wb-insight-card / wb-insight-content / wb-muted / wb-chip-row / pill。
 * 卡片按钮用 data-action 区分（置顶/删除，来自源页面长按动作）。
 * 页面接入由 Task 10 负责，这里不做页面导航。
 */

const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/** 兼容测试桩：逐节点摘除 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * 把闪念功能挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit () { refresh(); notify(core.view()) }

  function actionButton (action, label, id, handler) {
    const button = ui.el("button", { class: "btn", "data-action": action, "data-id": id, text: label })
    button.addEventListener("click", handler)
    return button
  }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()

    const quick = ui.el("div", { class: "wb-quick-add" }, [
      ui.el("input", { class: "wb-input", value: "", placeholder: "记下一条闪念…" }),
      ui.el("button", { class: "btn primary", text: "记下" })
    ])
    quick.children[1].addEventListener("click", function () {
      const text = String(quick.children[0].value || "").trim()
      if (!text) {
        platform.showToast({ title: "写点什么", icon: "none" })
        return
      }
      core.add({ content: text, tags: [] })
      platform.showToast({ title: "已记下", icon: "success" })
      commit()
    })

    const rows = vm.items.map(function (item) {
      const children = [
        ui.el("button", { class: "wb-insight-content", text: item.content }),
        ui.el("p", { class: "wb-muted", text: item.time + (item.pinned ? " · 置顶" : "") + (item.archived ? " · 已归档" : "") }),
        ui.el("div", { class: "wb-chip-row" }, item.tags.map(function (tag) { return ui.pill("#" + tag) })),
        actionButton("togglePin", item.pinned ? "取消置顶" : "置顶", item.id, function () {
          core.togglePin(item.id)
          platform.showToast({ title: item.pinned ? "已取消置顶" : "已置顶", icon: "success" })
          commit()
        }),
        actionButton("remove", "删除", item.id, function () {
          platform.showModal({
            title: "删除这条闪念？",
            content: "删除后无法恢复。",
            confirmText: "删除",
            confirmColor: "#E5484D"
          }).then(function (res) {
            if (!res || !res.confirm) return
            core.remove(item.id)
            platform.showToast({ title: "已删除", icon: "success" })
            commit()
          })
        })
      ]
      return ui.el("article", { class: "wb-insight-card" }, children)
    })
    if (!rows.length) rows.push(ui.empty("还没有闪念", "随手记下想法，之后再整理。"))

    container.appendChild(ui.pageHead({
      title: vm.title,
      sub: vm.count + " 条记录 · " + vm.pinnedCount + " 条置顶"
    }))
    container.appendChild(quick)
    container.appendChild(ui.el("div", { class: "wb-insight-list" }, rows))
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
