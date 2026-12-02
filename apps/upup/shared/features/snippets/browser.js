"use strict"
/**
 * snippets/browser.js —— 代码片段浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/tech/snippets/index.js:23-42，
 * class 名只用源页面真实存在的通用记录卡 class；简报的 wb-snippet-* 并不存在。
 *
 * 卡片按钮用 data-action 区分（收藏/复制/删除，均来自源页面事件方法）。
 * 复制走 platform.setClipboardData；core.copy() 只返回待复制内容。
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

function parseTags (text) {
  return String(text || "")
    .split(/[,，、\s]+/)
    .map(function (t) { return t.trim().replace(/^#/, "") })
    .filter(function (t) { return !!t })
}

/**
 * 把代码片段功能挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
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
        ui.el("p", { class: "wb-muted", text: item.languageLabel + " · " + item.time + " · " + item.lineCount + " 行" }),
        ui.el("p", { class: "wb-record-preview", text: item.excerpt }),
        ui.el("div", { class: "wb-chip-row" }, item.tags.map(function (tag) { return ui.pill(tag) })),
        actionButton("favorite", item.favorite ? "取消收藏" : "收藏", item.id, function () {
          core.toggle(item.id)
          platform.showToast({ title: item.favorite ? "已取消收藏" : "已收藏", icon: "none" })
          commit()
        }),
        actionButton("copy", "复制", item.id, function () {
          const result = core.copy(item.id)
          if (!result.code) {
            platform.showToast({ title: "没有可复制的代码", icon: "none" })
            return
          }
          platform.setClipboardData({ data: result.code }).then(function () {
            platform.showToast({ title: "已复制", icon: "success" })
          })
          notify()
        }),
        actionButton("remove", "删除", item.id, function () {
          platform.showModal({
            title: "删除片段？",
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
    if (!rows.length) rows.push(ui.empty("暂无代码片段", "可创建一条记录开始整理。"))

    container.appendChild(ui.pageHead({ title: vm.title, sub: "按语言整理可复用代码。" }))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建",
      onclick: function () {
        platform.showModal({
          title: "新建片段",
          editable: true,
          placeholderText: "标题;代码"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const title = String(parts[0] || "").trim()
          const code = String(parts.slice(1).join(";") || "")
          if (!title || !code.trim()) return
          core.add({ title: title, code: code, language: "typescript", tags: parseTags("") })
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
