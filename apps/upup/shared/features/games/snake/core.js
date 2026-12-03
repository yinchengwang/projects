"use strict"
/**
 * games/snake/core.js —— 贪吃蛇逻辑核（零 DOM）
 *
 * 照 game2048 范式：core 注入 engine + adapter，不 require 任何具体实现。
 * 按真实引擎签名工作：
 *   engine.createInitialState() 无参；engine.setDirection(state, dir) 原地改；
 *   engine.tick(state) 推进一帧、原地改（无 dt 参数）；engine.getGrid(state) 取渲染网格。
 * 真实字段是 snake / food / direction / score / isGameOver / speed，
 * 方向是枚举 0=上 1=右 2=下 3=左（engine.Direction）。
 * 适配器只用于 score / isOver / isWin（snake 的 isWin 恒 false）。
 * 对外 vm 字段保持简报口径：score / best / status / grid / over / won / cols / rows。
 */

/**
 * 创建贪吃蛇逻辑核。
 * @param {{engine: object, adapter: object, bestScore?: number, timeCap?: number}} opts
 * @returns {{start: Function, move: Function, tick: Function, pause: Function, resume: Function,
 *            view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.engine || !options.adapter) throw new Error("snake 核心需要注入 engine 与 adapter")
  const engine = options.engine
  const adapter = options.adapter
  const timeCap = Number(options.timeCap) || 5 * 60 * 1000

  let game = engine.createInitialState()
  const state = { status: "ready", startedAt: 0 }

  /** 字符串方向 → 真实引擎的方向枚举 */
  function toDirection (dir) {
    const D = engine.Direction || { UP: 0, RIGHT: 1, DOWN: 2, LEFT: 3 }
    const map = { up: D.UP, down: D.DOWN, left: D.LEFT, right: D.RIGHT }
    return map[dir]
  }

  function view () {
    const grid = engine.getGrid(game)
    return {
      score: adapter.score(game),
      best: Number(options.bestScore) || 0,
      status: state.status,
      over: adapter.isOver(game),
      won: adapter.isWin(game),
      grid: grid.map(function (row) { return row.slice() }),
      cols: grid[0] ? grid[0].length : 0,
      rows: grid.length,
      speed: Number(game.speed) || 0
    }
  }

  /** 开始 / 重新开始：新局 = 新 state 对象，结算闸门标记自然失效 */
  function start () {
    game = engine.createInitialState()
    state.status = "playing"
    state.startedAt = Date.now()
    return view()
  }

  function pause () {
    if (state.status === "playing") state.status = "paused"
    return view()
  }

  function resume () {
    if (state.status === "paused") state.status = "playing"
    return view()
  }

  /**
   * 推进一帧（不动方向）。
   * 节奏由渲染层按 view().speed 起定时器驱动；方向由 move() 设。
   * @param {number} [now] 当前时间戳（可注入，便于测试时间惩罚）
   */
  function tick (now) {
    if (state.status !== "playing") return view()
    engine.tick(game)
    const elapsed = now ? now - state.startedAt : Date.now() - state.startedAt
    if (elapsed > timeCap) {
      const penalty = Math.floor((elapsed - timeCap) / 1000)
      game.score = Math.max(0, Number(game.score || 0) - penalty)
    }
    if (adapter.isOver(game)) state.status = "over"
    return view()
  }

  /**
   * 设方向并推进一帧。
   * @param {string} dir up|down|left|right
   * @param {number} [now] 当前时间戳（可注入，便于测试时间惩罚）
   */
  function move (dir, now) {
    if (state.status !== "playing") return view()
    const d = toDirection(dir)
    if (d === undefined) return view()
    engine.setDirection(game, d)
    return tick(now)
  }

  return { start: start, move: move, tick: tick, pause: pause, resume: resume, view: view, state: state }
}

module.exports = { create: create }
