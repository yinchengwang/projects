"use strict"
/**
 * resources/browser.js —— 资源收藏浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/tech/resources/index.js:38-57，
 * class 名只用源页面真实存在的通用记录卡 class；简报的 wb-resource-* 不存在。
 *
 * 卡片按钮用 data-action 区分（打开/归档/删除，来自源页面事件方法）。
 * open() 在 core 层只返回待打开 url，browser 层通过注入的 openUrl 真正打开。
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
 * 把资源收藏功能挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, openUrl?: Function, onChanged?: Function}} [opts]
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function notify () { if (options.onChanged) options.onChanged(core.view()) }
  function commit () { refresh(); notify() }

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
        ui.el("p", { class: "wb-muted", text: item.categoryLabel + " · " + item.typeLabel + " · " + "★".repeat(item.stars) }),
        ui.el("p", { class: "wb-record-preview", text: item.excerpt }),
        actionButton("open", "打开", item.id, function () {
          const result = core.open(item.id)
          if (!result.url) {
            platform.showToast({ title: "没有可打开的链接", icon: "none" })
            return
          }
          if (typeof options.openUrl === "function") options.openUrl(result.url)
          notify()
        }),
        actionButton("archive", item.archived ? "取消归档" : "归档", item.id, function () {
          core.archive(item.id)
          platform.showToast({ title: item.archived ? "已取消归档" : "已归档", icon: "none" })
          commit()
        }),
        actionButton("remove", "删除", item.id, function () {
          platform.showModal({
            title: "删除资源？",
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
    if (!rows.length) rows.push(ui.empty("暂无资源收藏", "可创建一条记录开始整理。"))

    container.appendChild(ui.pageHead({ title: vm.title, sub: "汇总技术资源与链接。" }))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建",
      onclick: function () {
        platform.showModal({
          title: "新建资源",
          editable: true,
          placeholderText: "标题;链接"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const title = String(parts[0] || "").trim()
          const url = String(parts.slice(1).join(";") || "").trim()
          if (!title) return
          core.add({ title: title, url: url, type: "article", category: "frontend", stars: 3 })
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
