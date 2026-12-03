"use strict"
/**
 * games/sudoku/core.js —— 数独逻辑核（零 DOM）
 *
 * 照 game2048 范式：core 注入 engine + adapter。按真实引擎签名工作：
 *   createInitialState(difficulty) —— difficulty 0/1/2，0=简单不能当假值
 *   placeNumber(state,num) / eraseCell(state) / moveCursor(state,dx,dy) /
 *   setCursor(state,row,col) / selectNumber(state,num) / hint(state) —— 原地改
 * 真实 state 字段是 board / solution / cursorRow / cursorCol / emptyCount /
 * isGameOver / selectedNumber / hintCount（没有 score 字段，分数靠 adapter.score）。
 * 适配器 isWin === isOver（数独填满即胜利），判胜在引擎调用之后。
 * vm 对外字段保持简报口径：cells / cursor / selected / emptyCount / hintCount /
 * status / won / over / score。
 */

/**
 * @param {{engine: object, adapter: object, bestScore?: number}} opts
 * @returns {{start: Function, place: Function, erase: Function, moveCursor: Function,
 *            setCursor: Function, select: Function, hint: Function, view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.engine || !options.adapter) throw new Error("sudoku 核心需要注入 engine 与 adapter")
  const engine = options.engine
  const adapter = options.adapter
  let game = engine.createInitialState(0)
  const state = { game: game, status: "ready" }

  function sync () { game = state.game }

  function view () {
    const board = (game && game.board) || []
    const cells = board.map(function (row, r) {
      return row.map(function (cell, c) {
        return {
          row: r, col: c,
          value: Number(cell.value) || 0,
          isGiven: !!cell.isGiven,
          isConflict: !!cell.isConflict
        }
      })
    })
    return {
      status: state.status,
      cells: cells,
      cursorRow: Number(game.cursorRow) || 0,
      cursorCol: Number(game.cursorCol) || 0,
      selected: Number(game.selectedNumber) || 1,
      emptyCount: Number(game.emptyCount) || 0,
      hintCount: Number(game.hintCount) || 0,
      difficulty: Number(game.difficulty) || 0,
      score: adapter.score(game),
      best: Number(options.bestScore) || 0,
      won: adapter.isWin(game),
      over: adapter.isOver(game)
    }
  }

  /** 引擎全是原地改 state；每步之后统一判胜/结束 */
  function afterMove () {
    sync()
    if (adapter.isWin(game)) state.status = "won"
    else if (adapter.isOver(game)) state.status = "over"
    return view()
  }

  function start (difficulty) {
    const d = difficulty === undefined || difficulty === null ? 0 : Number(difficulty)
    state.game = engine.createInitialState(d)
    state.status = "playing"
    sync()
    return view()
  }

  function place (num) {
    if (state.status !== "playing") return view()
    engine.placeNumber(game, num)
    return afterMove()
  }

  function erase () {
    if (state.status !== "playing") return view()
    engine.eraseCell(game)
    return afterMove()
  }

  function moveCursor (dx, dy) {
    engine.moveCursor(game, dx, dy)
    return afterMove()
  }

  function setCursor (row, col) {
    engine.setCursor(game, row, col)
    return afterMove()
  }

  function select (num) {
    engine.selectNumber(game, num)
    return afterMove()
  }

  function hint () {
    if (state.status !== "playing") return view()
    engine.hint(game)
    return afterMove()
  }

  return {
    start: start, place: place, erase: erase, moveCursor: moveCursor,
    setCursor: setCursor, select: select, hint: hint, view: view, state: state
  }
}

module.exports = { create: create }
