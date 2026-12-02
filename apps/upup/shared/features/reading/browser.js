"use strict"
/**
 * reading/browser.js —— 读书浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/life/reading/index.js:39-57，
 * class 名只用源页面真实存在的通用记录卡 class；简报的 wb-reading-* 不存在。
 * 进度条用公共构件 ui.progressBar（class: progress / progress-fill / progress-label）。
 *
 * 卡片按钮用 data-action 区分（进度/删除，来自源页面事件方法）。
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
 * 把读书功能挂到容器上。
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
        ui.el("p", { class: "wb-muted", text: item.statusLabel + " · " + item.author }),
        ui.el("p", { class: "wb-record-preview", text: item.progressText + (item.rating ? " · ★".repeat(item.rating) : "") }),
        ui.progressBar(item.percent, { color: item.color }),
        actionButton("progress", "更新进度", item.id, function () {
          platform.showModal({
            title: "更新阅读进度",
            editable: true,
            placeholderText: "当前页码（总 " + item.total + " 页）"
          }).then(function (res) {
            if (!res || !res.confirm) return
            const page = Number(String(res.content || "").trim())
            if (!isFinite(page)) return
            core.progress(item.id, page)
            platform.showToast({ title: "进度已更新", icon: "success" })
            commit()
          })
        }),
        actionButton("remove", "删除", item.id, function () {
          platform.showModal({
            title: "删除这本书？",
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
    if (!rows.length) rows.push(ui.empty("暂无读书", "可创建一条记录开始整理。"))

    container.appendChild(ui.pageHead({ title: vm.title, sub: "跟踪阅读进度与书单。" }))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建",
      onclick: function () {
        platform.showModal({
          title: "新建图书",
          editable: true,
          placeholderText: "书名;总页数;当前页码"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const title = String(parts[0] || "").trim()
          if (!title) return
          core.add({
            title: title,
            totalPages: Number(parts[1]) || 0,
            currentPage: Number(parts[2]) || 0,
            status: "reading"
          })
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
