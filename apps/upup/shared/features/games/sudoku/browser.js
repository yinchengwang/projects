"use strict"
/**
 * games/sudoku/browser.js —— 数独浏览器渲染层
 *
 * 棋盘/数字键盘/章节列表迁自 client/games/pages/sudoku.js，class 逐字沿用
 * （games-page / game-sudoku-grid / game-sudoku-cell / fixed / error / selected /
 * game-dirs / game-keypad / game-dir / game-btn / game-actions / game-chapter）。
 * 引擎与适配器可注入；无 canvas、无键盘绑定（源页面数独只用按钮点击）。
 *
 * 首次挂载停在菜单态（显示章节 / 关卡列表），选关后才进 play ——
 * 无条件 phase="play" 会让章节与星级列表永不出现，玩家再也选不了关。
 * opts.autoStart === true 时直接按 opts.difficulty 开局（测试与直达链接用）。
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
 * @param {{engine?: object, adapter?: object, bestScore?: number, chapters?: Array,
 *          difficulty?: number, autoStart?: boolean, onChanged?: Function}} [opts]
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
          onclick: function () { toMenu() }
        })
      ])
      children.push(ui.panel({ title: "棋盘", children: [grid, actions] }))
      children.push(ui.panel({ title: "数字", children: [ui.el("div", { class: "game-dirs game-keypad" }, keys)] }))
    } else {
      const chapters = (options.chapters || []).map(function (ch) {
        // 章节数据带 levels（页面 loadChapters 的结构）时逐关渲染；
        // 只给章节（无 levels）时退化成「整章开局」按钮，不至于空白。
        const levels = Array.isArray(ch.levels) && ch.levels.length
          ? ch.levels
          : [{ id: ch.id === undefined ? 1 : ch.id, stars: ch.totalStars || 0, unlocked: true }]
        const levelButtons = levels.map(function (lv) {
          const button = ui.el("button", {
            class: "game-btn" + (lv.unlocked ? " primary" : ""),
            "data-level": String(lv.id),
            text: lv.stars > 0 ? String(lv.stars) + "★" : String(lv.id)
          })
          button.addEventListener("click", function () {
            if (!ch.unlocked || lv.unlocked === false) return
            play(ch.id, lv.id)
          })
          return button
        })
        return ui.el("div", { class: "game-chapter" }, [
          ui.el("p", {
            class: "block-title",
            text: "第 " + ch.id + " 章 · " + (ch.totalStars || 0) + "/" + (ch.maxStars || 0) + " 星"
              + (ch.unlocked ? "" : "（未解锁）")
          }),
          ui.el("div", { class: "game-dirs" }, levelButtons)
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

  /** 按章节-关卡开局（菜单里点关卡、或外部直达都走这里） */
  function play (chapter, level) {
    core.startLevel(chapter, level)
    phase = "play"
    refresh()
    notify()
    return core.view()
  }

  /** 回到章节菜单 */
  function toMenu () {
    phase = "menu"
    refresh()
    return core.view()
  }

  if (options.autoStart === true) {
    core.start(options.difficulty === undefined ? 0 : options.difficulty)
    phase = "play"
  }
  refresh()
  return {
    refresh: refresh,
    play: play,
    toMenu: toMenu,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
