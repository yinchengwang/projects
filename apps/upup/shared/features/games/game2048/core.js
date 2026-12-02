"use strict"
/**
 * games/game2048/core.js —— 2048 逻辑核（零 DOM）
 *
 * 引擎来自 shared/games/game2048.js（纯逻辑，无 canvas）。
 * 渲染（canvas 绘制）、计时器、存档都在 browser.js —— 这样小程序侧
 * 可以直接复用这里的 move/reset/view 逻辑，用自己的 canvas 组件画。
 *
 * 注：引擎 state 的真实字段是 board / bestScore / hasWon / isGameOver，
 * 且 engine.move 原地修改 state（返回 {moved, mergedTile}，没有 state 字段）；
 * 本文件只在内部做最小适配，对外视图仍保持简报口径：
 * score / best / status / hasWon / keepGoing / grid。
 */

/**
 * 创建 2048 逻辑核。
 * @param {{engine: object, adapter: object, timeCap?: number}} opts
 *        engine/adapter 必传：核心不 require 任何具体实现，便于小程序换渲染
 * @returns {{reset: Function, move: Function, view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.engine || !options.adapter) throw new Error("game2048 核心需要注入 engine 与 adapter")
  const engine = options.engine
  const adapter = options.adapter
  const timeCap = Number(options.timeCap) || 5 * 60 * 1000

  let game = engine.createInitialState()
  const state = { status: "ready", startedAt: 0, keepGoing: false }

  function view () {
    const board = game && game.board ? game.board : []
    return {
      score: Number((game && game.score) || 0),
      best: Number((game && game.bestScore) || 0),
      status: state.status,
      hasWon: !!(game && game.hasWon) && !state.keepGoing,
      keepGoing: state.keepGoing,
      grid: board.map(function (row) { return row.slice() })
    }
  }

  function reset () {
    game = engine.createInitialState()
    state.status = "playing"
    state.keepGoing = false
    state.startedAt = Date.now()
    return view()
  }

  /**
   * 走一步。
   * @param {string} direction up|down|left|right
   * @param {number} [now] 当前时间戳（可注入，便于测试用时惩罚）
   * @returns {object} 新视图模型
   */
  function move (direction, now) {
    if (state.status !== "playing") return view()
    const result = engine.move(game, direction)
    if (!result || !result.moved) return view()
    // engine.move 已原地改 game，result 只有 {moved, mergedTile}，不重新赋值
    const elapsed = now ? now - state.startedAt : Date.now() - state.startedAt
    if (elapsed > timeCap) {
      const penalty = Math.floor((elapsed - timeCap) / 1000)
      game.score = Math.max(0, Number(game.score || 0) - penalty)
    }
    // 胜利判定必须在移动之后：合成 2048 那一步才置 hasWon
    const won = adapter.isWin ? adapter.isWin(game) : !!game.hasWon
    if (won) state.status = "won"
    else if (adapter.isOver ? adapter.isOver(game) : !!game.isGameOver) state.status = "over"
    return view()
  }

  return { reset: reset, move: move, view: view, state: state }
}

module.exports = { create: create }
