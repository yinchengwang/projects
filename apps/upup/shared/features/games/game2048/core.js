"use strict"
/**
 * games/game2048/core.js —— 2048 逻辑核（零 DOM）
 *
 * 引擎来自 shared/games/game2048.js（纯逻辑，无 canvas）。
 * 本层只做状态映射与胜负/继续判定：不碰 DOM、不设计时器、不做存档。
 * 渲染与键盘由 browser.js 负责；最佳分存档留待 Task 14 页面接入时
 * 从外部传入（opts.bestScore）。
 *
 * 注：引擎 state 的真实字段是 board / bestScore / hasWon / isGameOver，
 * 且 engine.move 原地修改 state（返回 {moved, mergedTile}，没有 state 字段）；
 * 本文件只在内部做最小适配，对外视图仍保持简报口径：
 * score / best / status / hasWon / keepGoing / grid。
 */

/**
 * 创建 2048 逻辑核。
 * @param {{engine: object, adapter: object, timeCap?: number, bestScore?: number}} opts
 *        engine/adapter 必传：核心不 require 任何具体实现，便于小程序换渲染
 * @returns {{reset: Function, move: Function, continueAfterWin: Function, view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.engine || !options.adapter) throw new Error("game2048 核心需要注入 engine 与 adapter")
  const engine = options.engine
  const adapter = options.adapter
  const timeCap = Number(options.timeCap) || 5 * 60 * 1000

  let game = engine.createInitialState(options.bestScore)
  const state = { status: "ready", startedAt: 0, keepGoing: false }
  // 本步合并出的最大方块值（不是累积值）：与 legacy 的 result.mergedTile 同口径，
  // 成就层靠它判定「这一步合成到了 2048 / 4096」。reset() 与继续游戏后归零。
  let mergedTile = 0

  function view () {
    const board = game && game.board ? game.board : []
    return {
      score: Number((game && game.score) || 0),
      best: Number((game && game.bestScore) || 0),
      status: state.status,
      hasWon: !!(game && game.hasWon) && !state.keepGoing,
      keepGoing: state.keepGoing,
      mergedTile: mergedTile,
      grid: board.map(function (row) { return row.slice() })
    }
  }

  function reset () {
    game = engine.createInitialState(options.bestScore)
    mergedTile = 0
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
    // 每步先归零：这一步没合成任何方块时，view().mergedTile 必须是 0，
    // 不能残留上一步的值 —— 否则页面会拿旧值重复评成就。
    mergedTile = 0
    if (state.status !== "playing" && !(state.status === "won" && state.keepGoing)) return view()
    const result = engine.move(game, direction)
    if (!result || !result.moved) return view()
    // engine.move 已原地改 game，result 只有 {moved, mergedTile}，不重新赋值
    mergedTile = Number(result.mergedTile) || 0
    const elapsed = now ? now - state.startedAt : Date.now() - state.startedAt
    if (elapsed > timeCap) {
      const penalty = Math.floor((elapsed - timeCap) / 1000)
      game.score = Math.max(0, Number(game.score || 0) - penalty)
    }
    // 胜利判定必须在移动之后：合成 2048 那一步才置 hasWon
    const won = adapter.isWin ? adapter.isWin(game) : !!game.hasWon
    if (won && !state.keepGoing) state.status = "won"
    else if (adapter.isOver ? adapter.isOver(game) : !!game.isGameOver) state.status = "over"
    return view()
  }

  /**
   * 合成 2048 后继续游戏：通知引擎并把状态归一回可移动。
   * keepGoing 置位后 view().hasWon 永久收敛为 false（简报口径），
   * 后续移动不再重复进入 won 状态。
   * @returns {object} 新视图模型
   */
  function continueAfterWin () {
    if (engine.keepGoing) engine.keepGoing(game)
    mergedTile = 0
    state.keepGoing = true
    state.status = "playing"
    return view()
  }

  return { reset: reset, move: move, continueAfterWin: continueAfterWin, view: view, state: state }
}

module.exports = { create: create }
