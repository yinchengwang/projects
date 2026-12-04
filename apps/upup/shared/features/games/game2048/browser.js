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
 * 注：清空容器用 ui.clear（逐节点 removeChild），不用 innerHTML="" —— 测试桩
 * 的 innerHTML 赋值不会动 children，浏览器里两者行为等价。
 */

const createCore = require("./core.js").create
const engine = require("../../../games/game2048.js")
const adapter = require("../../../games/engine-adapter.js")
const ui = require("../../../ui.js")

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

  /**
   * 画一个填充的圆角矩形。
   *
   * 逐级降级，保证三种 ctx 都能跑：
   *   1. 原生 roundRect + fill —— 现代浏览器，真圆角
   *   2. 手画路径（beginPath/moveTo/quadraticCurveTo/closePath + fill）—— 老浏览器，真圆角
   *   3. 只有 fillRect —— 测试桩 / 极简 ctx，退化成直角（只是少圆角，不影响功能）
   * browser 层不依赖 client/ 下任何东西，只靠注入的 engine 与注入的 ctx。
   */
  function fillRoundRect (ctx, x, y, w, h, r) {
    const radius = Math.max(0, Math.min(r, w / 2, h / 2))
    const hasPath = typeof ctx.beginPath === "function" && typeof ctx.fill === "function"
    if (hasPath && typeof ctx.roundRect === "function") {
      ctx.beginPath()
      ctx.roundRect(x, y, w, h, radius)
      ctx.fill()
      return
    }
    if (hasPath && typeof ctx.moveTo === "function" && typeof ctx.quadraticCurveTo === "function" &&
        typeof ctx.closePath === "function") {
      ctx.beginPath()
      ctx.moveTo(x + radius, y)
      ctx.lineTo(x + w - radius, y)
      ctx.quadraticCurveTo(x + w, y, x + w, y + radius)
      ctx.lineTo(x + w, y + h - radius)
      ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h)
      ctx.lineTo(x + radius, y + h)
      ctx.quadraticCurveTo(x, y + h, x, y + h - radius)
      ctx.lineTo(x, y + radius)
      ctx.quadraticCurveTo(x, y, x + radius, y)
      ctx.closePath()
      ctx.fill()
      return
    }
    if (typeof ctx.fillRect === "function") ctx.fillRect(x, y, w, h)
  }

  /**
   * 绘制棋盘。
   *
   * 与 legacy（client/games/pages/game2048.js 的 draw()）等价：
   * 底板圆角 12、每格按 getTileColor 上色 + 圆角 8、数字按 getTextColor 且字号随位数变化。
   * 圆角半径按盘面尺寸等比缩放，这样换尺寸也不失真。
   */
  function draw (vm) {
    const ctx = getContext(canvas)
    if (!ctx) return
    const size = getSize()
    const cells = 4
    const scale = size.width / 400
    const cell = size.width / cells
    const gap = 8 * scale
    ctx.clearRect(0, 0, size.width, size.height)

    // 底板：深色圆角，与 legacy 同色
    if (ctx.fillStyle !== undefined) ctx.fillStyle = "#3c3a32"
    fillRoundRect(ctx, 0, 0, size.width, size.width, 12 * scale)

    vm.grid.forEach(function (row, r) {
      row.forEach(function (value, c) {
        if (!value) return
        const x = gap / 2 + c * cell + gap / 2
        const y = gap / 2 + r * cell + gap / 2
        const w = cell - gap
        const h = cell - gap

        if (ctx.fillStyle !== undefined) ctx.fillStyle = engine.getTileColor(value)
        fillRoundRect(ctx, x, y, w, h, 8 * scale)

        if (ctx.fillText) {
          if (ctx.fillStyle !== undefined) ctx.fillStyle = engine.getTextColor(value)
          // 字号随位数变小，与 legacy 同一套阈值
          if (ctx.font !== undefined) {
            const px = (value >= 1024 ? 28 : value >= 128 ? 34 : 40) * scale
            ctx.font = "bold " + Math.round(px) + "px sans-serif"
          }
          if (ctx.textAlign !== undefined) ctx.textAlign = "center"
          if (ctx.textBaseline !== undefined) ctx.textBaseline = "middle"
          ctx.fillText(String(value), x + w / 2, y + h / 2)
        }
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
      ui.clear(container)
    },
    core: core,
    onKey: onKey
  }
}

module.exports = { mount: mount }
