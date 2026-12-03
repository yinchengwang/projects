"use strict"
/**
 * knowledge/quiz/browser.js —— 题库练习浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/learn/quiz/index.js:50-249，
 * class 名逐字保留（kh-page / kh-tabs / kh-tab / kh-chip / kh-input /
 * kh-list-row / kh-row-btn / kh-quiz-meta / kh-quiz-stem / kh-options /
 * kh-option / kh-result / kh-actions / kh-btn），原有页面断言依然有效。
 *
 * tab 不只是高亮：refresh() 按 vm.mode 分支渲染不同内容 ——
 * plan（默认）→ 答题面板，wrong → 错题本，stats → 本轮统计。
 * core 的 MODES 里「题目列表」没有对应的 view 数据（core 只暴露当前题、
 * 错题本与进度），按「不留装饰按钮」的原则过滤掉，不渲染那个 tab。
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
 * UI 支持的视图模式。
 * core 的 MODES 有 4 个（plan/list/wrong/stats），但 view() 只暴露当前题、
 * 错题本与进度 —— 「题目列表」没有对应数据，渲染出来只能是空壳，
 * 所以这里把它挡掉：宁可少一个 tab，也不放一个点了没反应的装饰按钮。
 */
const UI_MODES = ["plan", "wrong", "stats"]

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

  /** 答题面板（plan 模式的现有渲染，保持原样） */
  function quizPanel (vm) {
    if (!vm.quiz) {
      return ui.panel({
        title: "答题",
        children: [ui.empty("没有题目", "回到今日计划开始一轮")]
      })
    }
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
    return ui.panel({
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
    })
  }

  /** 错题本：用 vm.wrongBook（core 已有的数据） */
  function wrongPanel (vm) {
    const rows = vm.wrongBook.map(function (w) {
      return ui.el("div", { class: "kh-list-row" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: w.question }),
          ui.el("div", { class: "kh-list-sub", text: "上次作答：" + w.lastAnswer + " · " + w.wrongAt })
        ])
      ])
    })
    return ui.panel({
      title: "错题本 · " + rows.length + " 题",
      children: [rows.length ? ui.el("div", { class: "kh-list" }, rows) : ui.empty("错题本是空的", "答错的题会自动进这里")]
    })
  }

  /** 统计：用 vm.progress（本轮作答数与正确率） */
  function statsPanel (vm) {
    const p = vm.progress
    return ui.el("div", {}, [
      ui.statGrid([
        { label: "本轮已答", value: String(p.answered) },
        { label: "答对", value: String(p.correct) },
        { label: "正确率", value: p.rate + "%" },
        { label: "本轮题目", value: String(p.total) }
      ]),
      ui.panel({
        title: "本轮进度",
        children: [
          ui.progressBar(p.total ? Math.round(p.answered / p.total * 100) : 0, { label: "已答 / 总题" }),
          ui.el("p", { class: "kh-list-sub", text: "错题 " + vm.wrongBook.length + " 题" })
        ]
      })
    ])
  }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const tabs = (vm.modes || []).filter(function (m) {
      return UI_MODES.indexOf(m.key) >= 0
    }).map(function (m) {
      return ui.el("button", {
        class: "kh-tab" + (m.active ? " is-active" : ""),
        text: m.label,
        "data-mode": m.key,
        onclick: function () { commit(core.setMode(m.key)) }
      })
    })
    const page = ui.el("div", { class: "kh-page" }, [
      ui.pageHead({ eyebrow: "Reading Radar", title: "题库练习", sub: "7 大技术栈 · 5 种题型" }),
      ui.el("div", { class: "kh-tabs" }, tabs)
    ])

    if (vm.mode === "wrong") {
      page.appendChild(wrongPanel(vm))
    } else if (vm.mode === "stats") {
      page.appendChild(statsPanel(vm))
    } else {
      page.appendChild(quizPanel(vm))
      page.appendChild(ui.el("div", { class: "kh-list" }, [
        ui.el("div", { class: "kh-list-row" }, [
          ui.el("div", { class: "kh-list-main" }, [
            ui.el("div", { class: "kh-list-title", text: "已答 " + vm.progress.answered + " / " + vm.progress.total }),
            ui.el("div", { class: "kh-list-sub", text: "正确率 " + vm.progress.rate + "% · 错题 " + vm.wrongBook.length + " 题" })
          ])
        ])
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
