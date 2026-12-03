"use strict"
/**
 * games/match3/browser.js —— 三消浏览器渲染层
 *
 * 棋盘/关卡面板迁自 client/games/pages/match3.js，class 逐字沿用
 * （games-page / game-match3-grid / game-match3-cell / selected / empty /
 * game-goals / game-btn / game-actions）。交换后走 core 的回合结算，
 * 测试只断言 DOM 结构与状态，不测像素。
 */

const createCore = require("./core.js").create
const match3 = require("../../../games/match3.js")
const adapter = require("../../../games/engine-adapter.js")
const ui = require("../../../ui.js")

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{engine?: object, adapter?: object, level?: number, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({
    engine: options.engine || match3,
    adapter: options.adapter || adapter.getAdapter("match3")
  })
  let destroyed = false
  let selected = ""

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const children = [
      ui.pageHead({
        eyebrow: "消消乐",
        title: "第 " + vm.level + " 关 · " + vm.chapterName,
        sub: vm.levelTypeName + " · 得分 " + vm.score + " · 剩余 " + vm.moves + " 步"
      })
    ]
    const grid = ui.el("div", { class: "game-match3-grid" })
    vm.cells.forEach(function (cell) {
      const classes = ["game-match3-cell"]
      if (selected === cell.pos) classes.push("selected")
      if (!cell.hasGem) classes.push("empty")
      const button = ui.el("button", {
        class: classes.join(" "), text: cell.elementEmoji || cell.obstacleEmoji || ""
      })
      if (cell.bg && button.style !== undefined) button.style.background = cell.bg
      button.addEventListener("click", function () {
        if (!selected) { selected = cell.pos; refresh(); return }
        const from = selected
        selected = ""
        const next = core.swap(from, cell.pos)
        if (next.status !== "playing") selected = ""
        refresh()
        notify(next)
      })
      grid.appendChild(button)
    })
    const goals = vm.goals.map(function (g) {
      return ui.pill(g.emoji + " " + g.current + "/" + g.target, g.current >= g.target ? "ok" : "")
    })
    children.push(ui.panel({
      title: vm.status === "won" ? "通关！获得 " + vm.stars + " 星"
        : (vm.status === "lost" ? "本关失败" : "目标"),
      children: [
        ui.el("div", { class: "game-goals" }, goals),
        grid,
        ui.el("div", { class: "game-actions" }, [
          ui.el("button", { class: "game-btn primary", text: "重玩本关", onclick: function () { core.retry(); refresh() } }),
          ui.el("button", { class: "game-btn", text: "返回章节", onclick: function () { core.view(); refresh() } })
        ])
      ]
    }))
    container.appendChild(ui.el("div", { class: "games-page" }, children))
    if (options.onChanged) options.onChanged(vm)
  }

  function notify (vm) { if (options.onChanged) options.onChanged(vm) }

  core.start(options.level || 1)
  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
