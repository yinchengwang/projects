"use strict"
/**
 * games/sudoku/browser.js —— 数独浏览器渲染层
 *
 * 棋盘/数字键盘/章节列表迁自 client/games/pages/sudoku.js，class 逐字沿用
 * （games-page / game-sudoku-grid / game-sudoku-cell / fixed / error / selected /
 * game-dirs / game-keypad / game-dir / game-btn / game-actions / game-chapter）。
 * 引擎与适配器可注入；无 canvas、无键盘绑定（源页面数独只用按钮点击）。
 */

const createCore = require("./core.js").create
const sudoku = require("../../../games/sudoku.js")
const adapter = require("../../../games/engine-adapter.js")
const ui = require("../../../ui.js")

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{engine?: object, adapter?: object, bestScore?: number, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({
    engine: options.engine || sudoku,
    adapter: options.adapter || adapter.getAdapter("sudoku"),
    bestScore: options.bestScore
  })
  let destroyed = false
  let phase = "menu"

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const children = [
      ui.pageHead({
        eyebrow: "数独",
        title: phase === "play" ? "数独进行中" : "挑一个章节",
        sub: phase === "play"
          ? "空格 " + vm.emptyCount + " · 提示 " + vm.hintCount + " 次"
          : "每章 10 关，拿到星数才能解锁下一章"
      })
    ]
    if (phase === "play") {
      const grid = ui.el("div", { class: "game-sudoku-grid" })
      vm.cells.forEach(function (row, r) {
        row.forEach(function (cell, c) {
          const classes = ["game-sudoku-cell"]
          if (cell.isGiven) classes.push("fixed")
          if (cell.isConflict) classes.push("error")
          if (r === vm.cursorRow && c === vm.cursorCol) classes.push("selected")
          const button = ui.el("button", {
            class: classes.join(" "), text: cell.value ? String(cell.value) : ""
          })
          button.addEventListener("click", function () { core.setCursor(r, c); refresh() })
          grid.appendChild(button)
        })
      })
      const keys = []
      for (let n = 1; n <= 9; n++) {
        const button = ui.el("button", { class: "game-dir", text: String(n) })
        button.addEventListener("click", function () { core.place(n); refresh(); notify() })
        keys.push(button)
      }
      const actions = ui.el("div", { class: "game-actions" }, [
        ui.el("button", {
          class: "game-btn", text: "擦除",
          onclick: function () { core.erase(); refresh() }
        }),
        ui.el("button", {
          class: "game-btn", text: "提示",
          onclick: function () { core.hint(); refresh() }
        }),
        ui.el("button", {
          class: "game-btn", text: "返回章节",
          onclick: function () { phase = "menu"; refresh() }
        })
      ])
      children.push(ui.panel({ title: "棋盘", children: [grid, actions] }))
      children.push(ui.panel({ title: "数字", children: [ui.el("div", { class: "game-dirs game-keypad" }, keys)] }))
    } else {
      const chapters = (options.chapters || []).map(function (ch) {
        return ui.el("div", { class: "game-chapter" }, [
          ui.el("button", {
            class: "game-btn" + (ch.unlocked ? " primary" : ""),
            text: "第 " + ch.id + " 章 · " + ch.totalStars + "/" + ch.maxStars + " 星" + (ch.unlocked ? "" : "（未解锁）"),
            onclick: function () {
              if (!ch.unlocked) return
              core.start(ch.difficulty === undefined ? ch.id - 1 : ch.difficulty)
              phase = "play"
              refresh()
              notify()
            }
          })
        ])
      })
      children.push(chapters.length
        ? ui.panel({ title: "章节", children: chapters })
        : ui.panel({ children: [ui.empty("还没有章节数据", "刷新试试")] }))
    }
    container.appendChild(ui.el("div", { class: "games-page" }, children))
    if (options.onChanged) options.onChanged(vm)
  }

  function notify () { if (options.onChanged) options.onChanged(core.view()) }

  core.start(options.difficulty === undefined ? 0 : options.difficulty)
  phase = "play"
  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
