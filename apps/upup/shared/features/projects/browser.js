"use strict"
/**
 * projects/browser.js —— 项目集浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/projects/index.js:38-70，
 * class 名逐字沿用源页面专用卡：wb-project-list / wb-project-card /
 * wb-project-open / wb-muted / wb-chip-row / pill / btn primary。
 * 进度条用公共构件 ui.progressBar。
 * 卡片按钮用 data-action 区分（进度/删除，删除来自源页面长按动作）。
 * 页面接入由 Task 10 负责，这里不做页面导航与链接复制。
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
 * 把项目集功能挂到容器上。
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
      return ui.el("article", { class: "wb-project-card" }, [
        ui.el("button", { class: "wb-project-open", text: item.name + " · " + item.statusLabel }),
        ui.el("p", { class: "wb-muted", text: item.description || "暂无简介" }),
        ui.el("div", { class: "wb-chip-row" }, item.techStack.map(function (tag) { return ui.pill(tag) })),
        ui.el("p", { class: "wb-muted", text: item.highlights.join(" · ") }),
        ui.progressBar(item.percent, { color: item.color }),
        actionButton("progress", "更新进度", item.id, function () {
          platform.showModal({
            title: "更新项目进度",
            editable: true,
            placeholderText: "百分比（0-100）"
          }).then(function (res) {
            if (!res || !res.confirm) return
            const n = Number(String(res.content || "").trim())
            if (!isFinite(n)) return
            core.progress(item.id, n)
            platform.showToast({ title: "进度已更新", icon: "success" })
            commit()
          })
        }),
        actionButton("remove", "删除", item.id, function () {
          platform.showModal({
            title: "删除这个项目？",
            content: "「" + item.name + "」删除后无法恢复。",
            confirmText: "删除",
            confirmColor: "#E5484D"
          }).then(function (res) {
            if (!res || !res.confirm) return
            core.remove(item.id)
            platform.showToast({ title: "已删除", icon: "success" })
            commit()
          })
        })
      ])
    })
    if (!rows.length) rows.push(ui.empty("还没有项目", "添加一个项目，整理技术栈与成果。"))

    container.appendChild(ui.pageHead({
      title: vm.title,
      sub: vm.count + " 个项目 · " + vm.activeCount + " 个进行中"
    }))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建项目",
      onclick: function () {
        platform.showModal({
          title: "新建项目",
          editable: true,
          placeholderText: "项目名称;简介"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const name = String(parts[0] || "").trim()
          if (!name) return
          core.add({ name: name, description: String(parts.slice(1).join(";") || "").trim() })
          commit()
        })
      }
    }))
    container.appendChild(ui.el("div", { class: "wb-project-list" }, rows))
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
