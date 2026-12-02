"use strict"
/**
 * knowledge/review/browser.js —— 复习计划浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/learn/review/index.js:44-141，
 * class 名逐字保留（kh-page / kh-tabs / kh-tab / kh-quiz-meta / kh-quiz-stem /
 * kh-quality-row / kh-actions / kh-btn / kh-form / kh-input / kh-textarea / stat-grid）。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store?: object, reviewModule?: object, nowIso?: string, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store, reviewModule: options.reviewModule, nowIso: options.nowIso })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })
    const tabs = [
      { key: "due", label: "待复习" },
      { key: "all", label: "全部" },
      { key: "done", label: "已掌握" }
    ].map(function (t) {
      return ui.el("button", {
        class: "kh-tab" + (vm.tab === t.key ? " is-active" : ""), text: t.label,
        onclick: function () { commit(core.switchTab(t.key)) }
      })
    })

    page.appendChild(ui.pageHead({ eyebrow: "Reading Radar", title: "复习计划", sub: "SM-2 间隔重复，到期才复习" }))
    page.appendChild(ui.statGrid([
      { label: "待复习", value: String(vm.stats.due) },
      { label: "全部卡片", value: String(vm.stats.all) },
      { label: "已掌握", value: String(vm.stats.done) }
    ]))
    page.appendChild(ui.el("div", { class: "kh-tabs" }, tabs))

    if (!vm.current) {
      page.appendChild(ui.panel({ title: "当前卡片", children: [ui.empty("这个视图没有卡片", "换个标签或新增一张")] }))
    } else {
      const cur = vm.current
      const children = [
        ui.el("div", { class: "kh-quiz-meta" }, [
          ui.pill(cur.domain || "通用", "accent"),
          ui.pill("第 " + (cur.repetitions + 1) + " 次复习"),
          ui.pill("下次 " + (cur.next || "—"))
        ]),
        ui.el("p", { class: "kh-quiz-stem", text: cur.question })
      ]
      if (vm.revealed) {
        children.push(ui.el("p", { class: "reason", text: cur.answer }))
        const qualityLabels = ["完全忘了", "很模糊", "有点印象", "想起来了", "比较熟练", "完全掌握"]
        children.push(ui.el("div", { class: "kh-quality-row" }, vm.qualities.map(function (q) {
          return ui.el("button", {
            class: "kh-btn", text: q + " · " + qualityLabels[q],
            onclick: function () { commit(core.rate(q)) }
          })
        })))
      } else {
        children.push(ui.el("div", { class: "kh-actions" }, [
          ui.el("button", {
            class: "kh-btn primary", text: "显示答案",
            onclick: function () { commit(core.reveal()) }
          })
        ]))
      }
      children.push(ui.el("div", { class: "kh-actions" }, [
        ui.el("button", { class: "kh-btn", text: "下一张", onclick: function () { commit(core.nextCard()) } })
      ]))
      page.appendChild(ui.panel({ title: "当前卡片", children: children }))
    }

    if (vm.showAdd) {
      const question = ui.el("input", { class: "kh-input", placeholder: "问题" })
      question.addEventListener("input", function (e) { core.setForm("question", e.target.value) })
      const answer = ui.el("textarea", { class: "kh-textarea", placeholder: "答案" })
      answer.addEventListener("input", function (e) { core.setForm("answer", e.target.value) })
      page.appendChild(ui.panel({
        title: "新增卡片",
        children: [
          ui.el("div", { class: "kh-form" }, [question, answer]),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "取消", onclick: function () { commit(core.closeAdd()) } }),
            ui.el("button", { class: "kh-btn primary", text: "保存", onclick: function () { commit(core.saveCard()) } })
          ])
        ]
      }))
    } else {
      page.appendChild(ui.el("div", { class: "kh-actions" }, [
        ui.el("button", { class: "kh-btn primary", text: "新增卡片", onclick: function () { commit(core.openAdd()) } })
      ]))
    }

    container.appendChild(page)
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
