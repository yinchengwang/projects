"use strict"
/**
 * games/snake/browser.js —— 贪吃蛇浏览器渲染层
 *
 * canvas 绘制、方向按钮与键盘绑定迁自 client/games/pages/snake.js，
 * class 逐字沿用源页面（games-page / game-canvas-wrap / game-dir / game-btn /
 * game-actions / game-dirs）。getContext / getSize 可注入，供测试用调用计数断言。
 *
 * 节奏由本层持有：源页面在 features 非空时把 #gm-feature-root 渲染成空容器，
 * 页面的 startLoop 驱动的是页面自己的 __game，legacy 画布与循环都失效 ——
 * 所以 tick 定时器必须收进功能类，否则功能类路径下蛇永远不动、永不 over。
 * 定时器按 core.view().speed 设间隔，速度变化（吃到食物后变快）时重启；
 * unmount 停表，over/won 后不再推进。
 *
 * 开局同样收在本层：mount 只渲染，不调 core.start()（默认停在 ready，蛇静止），
 * 必须由玩家点「开始」（或 opts.autoStart === true 直达链接）才真正开局。
 * 否则「挂载即开局 → 撞死 → 页面写低分 → setData 重挂 → 再开局」会无限循环。
 * 三个动作按钮同页面的 legacy 版本：开始/暂停/继续（同一按钮按 status 换文案与
 * data-action）、重开；class 只用页面已有的 game-btn / game-btn primary / game-actions。
 * opts.autoTick === false 保留「start 后也不自动推帧」的语义（测试 / 逐帧调试用），
 * setInterval / clearInterval 亦可注入，测试不必依赖真实 100ms 定时器。
 */

const createCore = require("./core.js").create
const engine = require("../../../games/snake.js")
const adapter = require("../../../games/engine-adapter.js")
const ui = require("../../../ui.js")

/** 逐节点摘除，兼容 dom-stub（innerHTML 赋值不动 children） */
function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{engine?: object, adapter?: object, bestScore?: number, timeCap?: number,
 *          autoStart?: boolean, autoTick?: boolean,
 *          getContext?: Function, getSize?: Function, onChanged?: Function,
 *          setInterval?: Function, clearInterval?: Function}} [opts]
 * @returns {{refresh: Function, step: Function, unmount: Function, core: object,
 *            onKey: Function, action: Function, getTimer: Function}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({
    engine: options.engine || engine,
    adapter: options.adapter || adapter.getAdapter("snake"),
    bestScore: options.bestScore,
    timeCap: options.timeCap
  })
  const getContext = options.getContext || function (canvas) { return canvas.getContext("2d") }
  const getSize = options.getSize || function () { return { w: 320, h: 240 } }
  const autoTick = options.autoTick !== false
  const setTimer = options.setInterval || function (cb, ms) { return setInterval(cb, ms) }
  const clearTimer = options.clearInterval || function (id) { clearInterval(id) }
  let destroyed = false
  let canvas = null
  let timer = null
  let timerSpeed = 0

  /** 绘制：网格值 0 空 / 1 蛇身 / 2 食物 / 3 蛇头（与源页面配色一致） */
  function draw (vm) {
    const ctx = getContext(canvas)
    if (!ctx) return
    const size = getSize()
    const cols = vm.cols || 20
    const rows = vm.rows || 15
    const cell = Math.min(size.w / cols, size.h / rows)
    const offsetX = (size.w - cell * cols) / 2
    const offsetY = (size.h - cell * rows) / 2
    ctx.clearRect(0, 0, size.w, size.h)
    vm.grid.forEach(function (row, r) {
      row.forEach(function (v, c) {
        if (!v) return
        ctx.beginPath()
        ctx.fillStyle = v === 2 ? "#ff6b6b" : v === 3 ? "#51cf66" : "#38d9a9"
        const inset = v === 3 ? 1 : 2
        // 圆角路径用基础指令画（源页面 roundRect 的四段弧线简化为矩形路径，
        // 测试只断言调用计数，不测像素）
        ctx.moveTo(offsetX + c * cell + inset, offsetY + r * cell + inset)
        ctx.lineTo(offsetX + c * cell + cell - inset, offsetY + r * cell + inset)
        ctx.lineTo(offsetX + c * cell + cell - inset, offsetY + r * cell + cell - inset)
        ctx.lineTo(offsetX + c * cell + inset, offsetY + r * cell + cell - inset)
        ctx.closePath()
        ctx.fill()
      })
    })
  }

  /** 停表：间隔变更、暂停、终局、卸载都走这里 */
  function stopTimer () {
    if (timer !== null) {
      clearTimer(timer)
      timer = null
      timerSpeed = 0
    }
  }

  /** 单步推进并重绘，供定时器与测试直接调用 */
  function step () {
    if (destroyed) return core.view()
    const vm = core.tick()
    refresh()
    if (vm.status !== "playing") stopTimer()
    return vm
  }

  /**
   * 按 vm.speed 同步定时器。
   * 速度没变就不动 —— 否则每次 refresh 都重建定时器，会把节奏拖慢。
   * 只有 playing 态才有表：ready / paused / over 一律停表（棋盘内容保留）。
   */
  function syncTimer (vm) {
    if (!autoTick || destroyed || vm.status !== "playing") {
      stopTimer()
      return
    }
    const speed = Number(vm.speed) || 0
    if (speed <= 0) {
      stopTimer()
      return
    }
    if (timer !== null && timerSpeed === speed) return
    stopTimer()
    timerSpeed = speed
    timer = setTimer(step, speed)
  }

  function refresh () {
    if (destroyed) return
    const vm = core.view()
    scoreBar.textContent = "得分 " + vm.score + " · 最高 " + vm.best
    // 主按钮：进行中显示「暂停」，暂停中显示「继续」，未开局 / 终局显示「开始」。
    // 文案与 data-action 同步改，点击处理只读 data-action，不另存状态。
    const playing = vm.status === "playing"
    actionBtn.textContent = playing ? "暂停" : (vm.status === "paused" ? "继续" : "开始")
    actionBtn.setAttribute("data-action", playing ? "pause" : "start")
    draw(vm)
    if (options.onChanged) options.onChanged(vm)
    syncTimer(vm)
  }

  /**
   * 按 data-action 派发玩家动作。
   * start：ready / over 时开新局；paused 时继续（按当前 speed 重新起表）。
   * pause：进行中暂停，停表但保留棋盘。
   * restart：任意状态重开一局。
   * @param {string} name start|pause|restart
   */
  function action (name) {
    if (destroyed) return core.view()
    const current = core.view().status
    if (name === "pause") {
      core.pause()
    } else if (name === "restart") {
      core.start()
    } else if (current === "paused") {
      core.resume()
    } else {
      core.start()
    }
    refresh()
    return core.view()
  }

  function onKey (event) {
    const map = {
      ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right"
    }
    const dir = map[event && event.key]
    if (!dir) return
    if (event.preventDefault) event.preventDefault()
    core.move(dir)
    refresh()
  }

  const size = getSize()
  // 位图尺寸必须和绘制坐标系一致：draw() 按 getSize() 的坐标画，
  // 不传 width/height 时 <canvas> 默认 300×150，CSS 再拉伸 → 坐标系与位图错位。
  canvas = ui.el("canvas", {
    class: "game-canvas",
    width: String(size.w),
    height: String(size.h)
  })
  const scoreBar = ui.el("div", { class: "snake-score" })
  const dirButtons = ["up", "down", "left", "right"].map(function (d) {
    const label = { up: "↑", down: "↓", left: "←", right: "→" }[d]
    const button = ui.el("button", { class: "game-dir", text: label })
    button.addEventListener("click", function () { core.move(d); refresh() })
    return button
  })
  const actionBtn = ui.el("button", { class: "game-btn primary", "data-action": "start", text: "开始" })
  actionBtn.addEventListener("click", function () { action(actionBtn.getAttribute("data-action")) })
  const restartBtn = ui.el("button", { class: "game-btn", "data-action": "restart", text: "重开" })
  restartBtn.addEventListener("click", function () { action("restart") })

  container.appendChild(scoreBar)
  container.appendChild(ui.el("div", { class: "game-canvas-wrap" }, [canvas]))
  container.appendChild(ui.el("div", { class: "game-dirs" }, dirButtons))
  container.appendChild(ui.el("div", { class: "game-actions" }, [actionBtn, restartBtn]))

  // 默认停在 ready：只有显式 autoStart 才直达开局（测试 / 直达链接）
  if (options.autoStart === true) core.start()
  refresh()

  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener("keydown", onKey)
  }

  return {
    refresh: refresh,
    step: step,
    action: action,
    unmount: function () {
      destroyed = true
      stopTimer()
      if (typeof window !== "undefined" && window.removeEventListener) window.removeEventListener("keydown", onKey)
      clearChildren(container)
    },
    core: core,
    onKey: onKey,
    getTimer: function () { return timer }
  }
}

module.exports = { mount: mount }
