"use strict"
/**
 * notes/browser.js —— 技术笔记浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/tech/notes/index.js:24-43，
 * 只使用源页面真实存在的 class（wb-record-list / wb-record-card / wb-muted /
 * wb-record-preview / wb-chip-row / pill / empty / btn / page-head），
 * 简报里的 wb-note-* 类名在源页面并不存在，不新造。
 *
 * 卡片上的动作按钮用 data-action 区分（沿用源页面的置顶/删除动作）。
 * 页面接入由 Task 10 负责；本功能类只提供可测的动作入口，不做页面导航。
 */

const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/** 解析标签：逗号、顿号、空格分隔，去 # 前缀（同 notes/detail.js:112-117） */
function parseTags (text) {
  return String(text || "")
    .split(/[,，、\s]+/)
    .map(function (t) { return t.trim().replace(/^#/, "") })
    .filter(function (t) { return !!t })
}

/**
 * 把技术笔记功能挂到容器上。
 * @param {HTMLElement} container 挂载点
 * @param {{store?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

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
        ui.el("p", { class: "wb-muted", text: item.categoryLabel + " · " + item.time }),
        ui.el("p", { class: "wb-record-preview", text: item.excerpt }),
        ui.el("div", { class: "wb-chip-row" }, item.tags.map(function (tag) { return ui.pill(tag) }))
      ]
      children.push(actionButton("pin", item.pinned ? "取消置顶" : "置顶", item.id, function () {
        core.togglePin(item.id)
        platform.showToast({ title: item.pinned ? "已取消置顶" : "已置顶", icon: "none" })
        commit(core.view())
      }))
      children.push(actionButton("remove", "删除", item.id, function () {
        platform.showModal({
          title: "删除笔记？",
          content: "「" + item.title + "」删除后无法恢复。",
          confirmText: "删除",
          confirmColor: "#E5484D"
        }).then(function (res) {
          if (!res || !res.confirm) return
          core.remove(item.id)
          platform.showToast({ title: "已删除", icon: "success" })
          commit(core.view())
        })
      }))
      return ui.el("article", { class: "wb-record-card" }, children)
    })
    if (!rows.length) rows.push(ui.empty("暂无笔记", "可创建一条记录开始整理。"))

    container.appendChild(ui.pageHead({
      title: vm.title,
      sub: "技术笔记、按置顶与更新时间排序。"
    }))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建",
      onclick: function () {
        platform.showModal({
          title: "新建笔记",
          editable: true,
          placeholderText: "标题（内容用英文分号分隔）"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const title = String(parts[0] || "").trim()
          const content = String(parts.slice(1).join(";") || "").trim()
          if (!title || !content) return
          core.add({
            title: title,
            content: content,
            category: "frontend",
            tags: parseTags("")
          })
          commit(core.view())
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
