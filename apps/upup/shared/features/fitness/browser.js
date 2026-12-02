"use strict"
/**
 * fitness/browser.js —— 健身浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/life/fitness/index.js:37-55，
 * class 名只用源页面真实存在的通用记录卡 class；简报的 wb-fitness-* 不存在。
 * 顶部本周汇总用 ui.statGrid（公共构件，源页面 stats 数据同构）。
 * 卡片按钮用 data-action 区分（删除，来自源页面长按动作）。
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
 * 把健身功能挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit () { refresh(); notify(core.view()) }

  function removeButton (id, title) {
    const button = ui.el("button", { class: "btn", "data-action": "remove", "data-id": id, text: "删除" })
    button.addEventListener("click", function () {
      platform.showModal({
        title: "删除这条记录？",
        content: "「" + title + "」删除后无法恢复。",
        confirmText: "删除",
        confirmColor: "#E5484D"
      }).then(function (res) {
        if (!res || !res.confirm) return
        core.remove(id)
        platform.showToast({ title: "已删除", icon: "success" })
        commit()
      })
    })
    return button
  }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const rows = vm.items.map(function (item) {
      const children = [
        ui.el("strong", { text: item.name }),
        ui.el("p", { class: "wb-muted", text: item.dateLabel + " · " + item.typeLabel }),
        ui.el("p", { class: "wb-record-preview", text: item.duration + " · " + item.calories + " 千卡" }),
        removeButton(item.id, item.name)
      ]
      return ui.el("article", { class: "wb-record-card" }, children)
    })
    if (!rows.length) rows.push(ui.empty("暂无健身", "可创建一条记录开始整理。"))

    container.appendChild(ui.pageHead({ title: vm.title, sub: "记录训练项目与时长。" }))
    container.appendChild(ui.statGrid([
      { label: "本周次数", value: String(vm.weekCount) },
      { label: "本周时长", value: vm.weekMinutes + " 分钟" },
      { label: "本周消耗", value: vm.weekCalories + " 千卡" }
    ]))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建",
      onclick: function () {
        platform.showModal({
          title: "新建训练",
          editable: true,
          placeholderText: "名称;时长（分钟）"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const name = String(parts[0] || "").trim()
          const duration = Number(parts[1]) || 0
          if (!name || duration <= 0) return
          core.add({ name: name, durationMin: duration })
          commit()
        })
      }
    }))
    container.appendChild(ui.el("div", { class: "wb-record-list" }, rows))
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
