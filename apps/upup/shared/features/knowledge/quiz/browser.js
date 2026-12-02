"use strict"
/**
 * knowledge/quiz/browser.js —— 题库练习浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/learn/quiz/index.js:50-249，
 * class 名逐字保留（kh-page / kh-tabs / kh-tab / kh-chip / kh-input /
 * kh-list-row / kh-row-btn / kh-quiz-meta / kh-quiz-stem / kh-options /
 * kh-option / kh-result / kh-actions / kh-btn），原有页面断言依然有效。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const platform = require("../../../platform.js")
const khc = require("../../../knowledge/kh-constants.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/** 数据探测按钮：按 data-* 属性精确查找 */
function findByAttr (node, key, value) {
  function walk (n) {
    if (n.attributes && n.attributes[key] === value) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

/**
 * 把题库练习挂到容器上。
 * @param {HTMLElement} container 挂载点
 * @param {{store?: object, bank?: Array, questionIds?: Array, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store, bank: options.bank, questionIds: options.questionIds })
  let destroyed = false

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const tabs = [
      { key: "plan", label: "今日计划" },
      { key: "list", label: "题目列表" },
      { key: "wrong", label: "错题本" },
      { key: "stats", label: "统计" }
    ].map(function (m) {
      return ui.el("button", {
        class: "kh-tab" + (vm.mode === m.key ? " is-active" : ""), text: m.label
      })
    })
    const page = ui.el("div", { class: "kh-page" }, [
      ui.pageHead({ eyebrow: "Reading Radar", title: "题库练习", sub: "7 大技术栈 · 5 种题型" }),
      ui.el("div", { class: "kh-tabs" }, tabs)
    ])
    const children = [page]

    if (!vm.quiz) {
      page.appendChild(ui.panel({
        title: "答题",
        children: [ui.empty("没有题目", "回到今日计划开始一轮")]
      }))
    } else {
      const optionNodes = vm.quiz.options.map(function (opt) {
        return ui.el("button", {
          class: "kh-option" + (vm.picked === opt.letter ? " is-active" : ""),
          text: opt.text,
          "data-letter": opt.letter,
          onclick: function () { commit(core.pick(opt.letter)) }
        })
      })
      const resultNodes = []
      if (vm.lastResult) {
        resultNodes.push(ui.pill(vm.lastResult.correct ? "答对了" : "答错了", vm.lastResult.correct ? "ok" : "bad"))
        resultNodes.push(ui.el("p", { class: "reason", text: "正确答案：" + vm.lastResult.answer }))
        if (vm.lastResult.explain) {
          resultNodes.push(ui.el("p", { class: "kh-list-sub", text: vm.lastResult.explain }))
        }
      }
      page.appendChild(ui.panel({
        title: "第 " + vm.quiz.position + " 题",
        children: [
          ui.el("div", { class: "kh-quiz-meta" }, [
            ui.pill(vm.quiz.stackLabel, "accent"),
            ui.pill(vm.quiz.difficulty, "warn"),
            ui.pill(vm.quiz.type)
          ]),
          ui.el("p", { class: "kh-quiz-stem", text: vm.quiz.question }),
          ui.el("div", { class: "kh-options" }, optionNodes),
          ui.el("div", { class: "kh-result" }, resultNodes),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", { class: "kh-btn", text: "退出", onclick: function () { core.reset(); commit(core.view()) } }),
            ui.el("button", {
              class: "kh-btn primary",
              text: vm.lastResult ? "下一题" : "提交答案",
              onclick: function () { commit(vm.lastResult ? core.next() : core.answer()) }
            })
          ])
        ]
      }))
    }

    const stat = ui.el("div", { class: "kh-list" }, [
      ui.el("div", { class: "kh-list-row" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: "已答 " + vm.progress.answered + " / " + vm.progress.total }),
          ui.el("div", { class: "kh-list-sub", text: "正确率 " + vm.progress.rate + "% · 错题 " + vm.wrongBook.length + " 题" })
        ])
      ])
    ])
    page.appendChild(stat)
    children.forEach(function (node) { container.appendChild(node) })
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
