"use strict"
/**
 * games/game2048/browser.js —— 2048 浏览器渲染层
 *
 * canvas 绘制与键盘绑定迁自 client/games/pages/game2048.js；
 * 键盘事件由本层注册与解绑，不做触摸绑定、不设计时器。
 * 存档不在本层：最佳分留待 Task 14 页面接入时通过 opts.bestScore 传入
 * （对应 gameStorage.get2048BestScore）。核心逻辑在 core.js。
 * getContext/getSize 可注入，供测试与不同渲染后端使用。
 *
 * 注：清空容器用 clearChildren（逐节点 removeChild），不用 innerHTML="" —— 测试桩
 * 的 innerHTML 赋值不会动 children，浏览器里两者行为等价。
 */

const createCore = require("./core.js").create
const engine = require("../../../games/game2048.js")
const adapter = require("../../../games/engine-adapter.js")
const ui = require("../../../ui.js")

/**
 * 清空容器：不用 innerHTML，逐节点 removeChild 兼容 dom-stub。
 * @param {object} node 容器节点
 */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * 把 2048 挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, engine?: object, adapter?: object, bestScore?: number,
 *          getContext?: Function, getSize?: Function, onChanged?: Function,
 *          timeCap?: number}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({
    engine: options.engine || engine,
    adapter: options.adapter || adapter.getAdapter("game2048"),
    timeCap: options.timeCap,
    bestScore: options.bestScore
  })
  const getContext = options.getContext || function (canvas) { return canvas.getContext("2d") }
  const getSize = options.getSize || function () { return { width: 400, height: 400 } }
  let destroyed = false
  let canvas = null
  let continueShown = false

  function draw (vm) {
    const ctx = getContext(canvas)
    if (!ctx) return
    const size = getSize()
    ctx.clearRect(0, 0, size.width, size.height)
    if (ctx.fillStyle !== undefined) ctx.fillStyle = "#faf8ef"
    ctx.fillRect(0, 0, size.width, size.height)
    const cell = size.width / 4
    vm.grid.forEach(function (row, r) {
      row.forEach(function (value, c) {
        if (!value) return
        if (ctx.fillStyle !== undefined) ctx.fillStyle = "#eee4da"
        ctx.fillRect(c * cell + 4, r * cell + 4, cell - 8, cell - 8)
        if (ctx.fillText) ctx.fillText(String(value), c * cell + cell / 2, r * cell + cell / 2)
      })
    })
  }

  function refresh () {
    if (destroyed) return
    const vm = core.view()
    scoreBar.textContent = "得分 " + vm.score + " · 最佳 " + vm.best
    draw(vm)
    // 只有合成 2048 那一局显示「继续游戏」；继续后状态归一，按钮自动摘除
    if (vm.status === "won" && !continueShown) {
      container.appendChild(continueBtn)
      continueShown = true
    } else if (vm.status !== "won" && continueShown) {
      container.removeChild(continueBtn)
      continueShown = false
    }
    if (options.onChanged) options.onChanged(vm)
  }

  function onKey (event) {
    const map = {
      ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right",
      w: "up", s: "down", a: "left", d: "right"
    }
    const dir = map[event.key]
    if (!dir) return
    if (event.preventDefault) event.preventDefault()
    core.move(dir)
    refresh()
  }

  // 容器：得分条 + canvas + 重开按钮（胜利时再追加继续按钮）
  canvas = ui.el("canvas", { class: "g2048-canvas", width: String(getSize().width), height: String(getSize().height) })
  const scoreBar = ui.el("div", { class: "g2048-score" })
  const restart = ui.el("button", {
    class: "btn primary", text: "重新开始",
    onclick: function () { core.reset(); refresh() }
  })
  const continueBtn = ui.el("button", {
    class: "btn primary g2048-continue", text: "继续游戏",
    onclick: function () { core.continueAfterWin(); refresh() }
  })
  container.appendChild(scoreBar)
  container.appendChild(canvas)
  container.appendChild(restart)

  core.reset()
  refresh()

  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener("keydown", onKey)
  }

  return {
    refresh: refresh,
    unmount: function () {
      destroyed = true
      if (typeof window !== "undefined" && window.removeEventListener) window.removeEventListener("keydown", onKey)
      clearChildren(container)
    },
    core: core,
    onKey: onKey
  }
}

module.exports = { mount: mount }
