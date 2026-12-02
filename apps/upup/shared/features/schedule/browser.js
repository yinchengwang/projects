"use strict"
/**
 * schedule/browser.js —— 日程浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/life/schedule/index.js:33-51，
 * class 名只用源页面真实存在的通用记录卡 class；简报的 wb-schedule-* 不存在。
 * 顶部按日期分组的标签用源页面的 pill（dateUtil.humanDay）。
 * 卡片按钮用 data-action 区分（完成/删除，来自源页面事件方法）。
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
 * 把日程功能挂到容器上。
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
    const rows = vm.items.map(function (item) {
      const children = [
        ui.el("strong", { text: item.title }),
        ui.el("p", { class: "wb-muted", text: item.dateLabel + " " + item.timeLabel + (item.location ? " · " + item.location : "") }),
        ui.el("p", { class: "wb-record-preview", text: item.note || (item.reminder ? "已设提醒" : "无提醒") }),
        actionButton("toggle", item.done ? "取消完成" : "完成", item.id, function () {
          core.toggle(item.id)
          platform.vibrateShort({ type: "light" })
          commit()
        }),
        actionButton("remove", "删除", item.id, function () {
          platform.showModal({
            title: "删除这条日程？",
            content: "「" + item.title + "」删除后无法恢复。",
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
      return ui.el("article", { class: "wb-record-card" }, children)
    })
    if (!rows.length) rows.push(ui.empty("暂无日程", "可创建一条记录开始整理。"))

    container.appendChild(ui.pageHead({ title: vm.title, sub: "查看近期安排与完成状态。" }))
    container.appendChild(ui.el("div", { class: "wb-chip-row" },
      core.byDate().map(function (group) { return ui.pill(group.dateLabel + " · " + group.items.length) })))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建",
      onclick: function () {
        platform.showModal({
          title: "新建日程",
          editable: true,
          placeholderText: "标题;日期;时间"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const title = String(parts[0] || "").trim()
          if (!title) return
          core.add({ title: title, date: String(parts[1] || "").trim(), time: String(parts[2] || "").trim() })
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
