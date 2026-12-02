"use strict"
/**
 * knowledge/interview-mock/browser.js —— 模拟面试浏览器渲染层
 *
 * 渲染代码迁自 client/knowledge/pages/interview/mock/index.js:68-219，
 * class 名逐字保留（kh-page / kh-chip / kh-btn / kh-quiz-stem / kh-textarea /
 * kh-list-row / kh-list-main / kh-list-title / kh-list-sub / reason / block / stat-grid）。
 *
 * 倒计时定时器收敛在本层：只在 step=interview 时启动，unmount/交卷时停止。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const platform = require("../../../platform.js")

/** 兼容测试桩：逐节点摘除，不用 innerHTML 清空 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store?: object, seedData?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store, seedData: options.seedData })
  let destroyed = false
  let timer = null

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }
  function commit (vm) { refresh(); notify(vm) }

  function stopTimer () {
    if (timer) { clearInterval(timer); timer = null }
  }
  function startTimer () {
    stopTimer()
    timer = setInterval(function () {
      if (destroyed) { stopTimer(); return }
      const vm = core.tick()
      if (vm.remaining <= 0) {
        stopTimer()
        commit(core.finish())
        return
      }
      refresh()
    }, 1000)
  }

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const page = ui.el("div", { class: "kh-page" })
    page.appendChild(ui.pageHead({ eyebrow: "Reading Radar", title: "模拟面试", sub: "配置 → 答题 → 评分报告" }))

    if (vm.step === "interview") {
      const q = vm.questions[vm.index]
      if (!q) {
        page.appendChild(ui.panel({ title: "答题", children: [ui.empty("没有题目", "回到配置页重新开始")] }))
      } else {
        const area = ui.el("textarea", { class: "kh-textarea", placeholder: "在这里作答" })
        area.value = vm.answers[vm.index] || ""
        area.addEventListener("input", function (e) { commit(core.answer(e.target.value)) })
        const minutes = Math.floor(vm.remaining / 60)
        const seconds = String(vm.remaining % 60).padStart(2, "0")
        page.appendChild(ui.panel({
          title: "第 " + (vm.index + 1) + " / " + vm.questions.length + " 题 · 剩余 " + minutes + ":" + seconds,
          children: [
            ui.el("p", { class: "kh-quiz-stem", text: q.question }),
            area,
            ui.el("div", { class: "kh-actions" }, [
              ui.el("button", { class: "kh-btn", text: "上一题", onclick: function () { commit(core.prev()) } }),
              ui.el("button", { class: "kh-btn primary", text: "下一题 / 交卷", onclick: function () { stopTimer(); commit(core.next()) } }),
              ui.el("button", { class: "kh-btn", text: "提前交卷", onclick: function () { stopTimer(); commit(core.finish()) } })
            ])
          ]
        }))
      }
    } else if (vm.step === "result") {
      const result = vm.result || { score: 0, questions: [] }
      const rows = (result.questions || []).map(function (q) {
        const ev = q.evaluation || { score: 0, feedback: "", suggestions: [] }
        return ui.block({
          title: q.question,
          children: [
            ui.el("p", { class: "reason", text: "作答：" + (q.answer || "（未作答）") }),
            ui.pill("得分 " + ev.score, ev.score >= 75 ? "ok" : "warn"),
            ui.el("p", { class: "kh-list-sub", text: ev.feedback })
          ]
        })
      })
      const content = [
        ui.statGrid([{ label: "本次得分", value: String(result.score) }]),
        ui.panel({
          title: "评分报告",
          children: rows.concat([
            ui.el("div", { class: "kh-actions" }, [
              ui.el("button", { class: "kh-btn", text: "回到配置", onclick: function () { commit(core.backConfig()) } })
            ])
          ])
        })
      ]
      content.forEach(function (node) { page.appendChild(node) })
    } else {
      const roleButtons = vm.roles.map(function (role) {
        return ui.el("button", {
          class: "kh-chip" + (vm.config.role === role ? " is-active" : ""), text: role,
          onclick: function () { commit(core.pick("role", role)) }
        })
      })
      const levelButtons = vm.levels.map(function (level) {
        return ui.el("button", {
          class: "kh-chip" + (vm.config.difficulty === level ? " is-active" : ""), text: level,
          onclick: function () { commit(core.pick("difficulty", level)) }
        })
      })
      const countButtons = [2, 3, 4].map(function (n) {
        return ui.el("button", {
          class: "kh-chip" + (vm.config.count === n ? " is-active" : ""), text: n + " 题",
          onclick: function () { commit(core.pick("count", n)) }
        })
      })
      page.appendChild(ui.panel({
        title: "面试配置",
        children: [
          ui.el("p", { class: "kh-list-sub", text: "岗位" }),
          ui.el("div", { class: "kh-chips" }, roleButtons),
          ui.el("p", { class: "kh-list-sub", text: "难度" }),
          ui.el("div", { class: "kh-chips" }, levelButtons),
          ui.el("p", { class: "kh-list-sub", text: "题量" }),
          ui.el("div", { class: "kh-chips" }, countButtons),
          ui.el("div", { class: "kh-actions" }, [
            ui.el("button", {
              class: "kh-btn primary", text: "开始面试",
              onclick: function () {
                commit(core.start())
                startTimer()
              }
            })
          ])
        ]
      }))
    }

    const historyRows = vm.history.map(function (s) {
      const open = ui.el("button", {
        class: "kh-btn", text: "看报告",
        onclick: function () { stopTimer(); commit(core.openHistory(s.id)) }
      })
      const del = ui.el("button", {
        class: "kh-btn danger", text: "删除",
        onclick: function () {
          platform.showModal({ title: "删除记录", content: "确定删除这场模拟面试？" }).then(function (res) {
            if (!res || !res.confirm) return
            commit(core.deleteHistory(s.id))
          })
        }
      })
      return ui.el("div", { class: "kh-list-row" }, [
        ui.el("div", { class: "kh-list-main" }, [
          ui.el("div", { class: "kh-list-title", text: s.role + " · " + s.difficulty }),
          ui.el("div", { class: "kh-list-sub", text: (s.date || "") + " · " + (s.totalScore || 0) + " 分 · " + (s.duration || 0) + " 分钟" })
        ]),
        open, del
      ])
    })
    page.appendChild(ui.panel({
      title: "历史记录 · " + vm.history.length + " 场",
      children: historyRows.length ? historyRows : [ui.empty("还没有模拟面试记录", "完成一场就会出现在这里")]
    }))

    container.appendChild(page)
  }

  function initialRefresh () {
    refresh()
  }
  initialRefresh()

  return {
    refresh: refresh,
    unmount: function () {
      destroyed = true
      stopTimer()
      clearChildren(container)
    },
    core: core
  }
}

module.exports = { mount: mount }
