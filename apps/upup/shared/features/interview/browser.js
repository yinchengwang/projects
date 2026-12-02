"use strict"
/**
 * interview/browser.js —— 面试题库浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/tech/interview/index.js:22-41，
 * class 名只用源页面真实存在的通用记录卡 class；简报的 wb-interview-* 不存在。
 *
 * 卡片按钮用 data-action 区分（收藏 / 标记复习 / 删除，来自源页面事件方法）。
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
 * 把面试题库功能挂到容器上。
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
        ui.el("strong", { text: item.question }),
        ui.el("p", { class: "wb-muted", text: item.categoryLabel + " · " + item.difficultyLabel }),
        ui.el("p", { class: "wb-record-preview", text: item.excerpt }),
        actionButton("favorite", item.starred ? "取消收藏" : "收藏", item.id, function () {
          core.toggle(item.id)
          platform.showToast({ title: item.starred ? "已取消收藏" : "已收藏", icon: "none" })
          commit()
        }),
        actionButton("review", "复习 " + item.reviewCount + " 次", item.id, function () {
          core.toggleReview(item.id)
          platform.showToast({ title: "已记录复习", icon: "success" })
          commit()
        }),
        actionButton("remove", "删除", item.id, function () {
          platform.showModal({
            title: "删除题目？",
            content: "「" + item.question + "」删除后无法恢复。",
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
    if (!rows.length) rows.push(ui.empty("暂无面试题", "可创建一条记录开始整理。"))

    container.appendChild(ui.pageHead({ title: vm.title, sub: "复习记录与难度一览。" }))
    container.appendChild(ui.el("button", {
      class: "btn primary",
      text: "新建",
      onclick: function () {
        platform.showModal({
          title: "新建题目",
          editable: true,
          placeholderText: "题目;答案"
        }).then(function (res) {
          if (!res || !res.confirm) return
          const parts = String(res.content || "").split(";")
          const question = String(parts[0] || "").trim()
          const answer = String(parts.slice(1).join(";") || "").trim()
          if (!question || !answer) return
          core.add({ question: question, answer: answer, category: "frontend", difficulty: "med" })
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
