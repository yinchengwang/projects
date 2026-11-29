"use strict"
/**
 * engine-adapter.js —— 把现有 4 个引擎包成统一契约
 *
 * 现有引擎各有各的导出（snake 导出 7 个函数、match3 导出 30+ 个），
 * 没有统一契约。新的 13 个引擎按统一契约写；旧的走这里包一层。
 *
 * 统一契约：
 *   init(opts)       → { state }
 *   move(state, act) → { state, events }
 *   tick(state, dt)  → { state, events }
 *   score(state)     → number
 *   isOver(state)    → boolean
 *   isWin(state)     → boolean
 */

const snake = require("./snake.js")
const game2048 = require("./game2048.js")
const sudoku = require("./sudoku.js")
const match3 = require("./match3.js")

/**
 * 空事件。
 * @returns {Array<object>}
 */
function noEvents () { return [] }

/**
 * 三消是否已结束。
 * match3 的 state 里没有 completed 字段，结束状态写在 status 上
 * （playing | won | lost）；关卡页也是这样判的。
 * @param {object} state
 * @returns {boolean}
 */
function isMatch3Over (state) {
  return state.status === "won" || state.status === "lost"
}

/**
 * 取适配器。
 * @param {string} game
 * @returns {object}
 */
function getAdapter (game) {
  const a = ADAPTERS[game]
  if (!a) throw new Error("没有这个游戏的适配器：" + game)
  return a
}

/** 4 个旧引擎的适配器 */
const ADAPTERS = {
  snake: {
    init: function () {
      // createInitialState() 无参；tick(state) 无 dt 参数，原地改 state
      return { state: snake.createInitialState() }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "setDirection") {
        // setDirection(state, newDir) 返回 undefined —— 原地改 state
        snake.setDirection(state, act.dir)
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state, dt) {
      // tick(state) 返回 undefined —— 原地改 state
      snake.tick(state)
      const events = []
      if (state.isGameOver) {
        events.push({ type: "snake.gameOver", score: state.score || 0 })
      }
      return { state: state, events: events }
    },
    score: function (state) { return Number(state.score) || 0 },
    isOver: function (state) { return !!state.isGameOver },
    isWin: function () { return false }
  },

  game2048: {
    init: function () {
      return { state: game2048.createInitialState(0) }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "move") {
        // move(state, direction) 返回 {moved, mergedTile}，state 原地改
        const result = game2048.move(state, act.dir)
        const events = []
        if (result && result.mergedTile) {
          events.push({ type: "game2048.merge", tileValue: result.mergedTile })
        }
        return { state: state, events: events }
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    // state.isGameOver 才是「不能动了」的标志，keepGoing 是「还能继续操作」
    isOver: function (state) { return !!state.isGameOver },
    isWin: function () { return false }
  },

  sudoku: {
    init: function (opts) {
      const o = opts || {}
      // createInitialState(difficulty)
      return { state: sudoku.createInitialState(o.difficulty || o.chapter || 1) }
    },
    move: function (state, action) {
      const act = action || {}
      let next = state
      if (act.type === "placeNumber") {
        // placeNumber(state, num) —— 在光标处放，不是指定坐标；原地改
        sudoku.placeNumber(state, act.num)
        next = state
      } else if (act.type === "eraseCell") {
        sudoku.eraseCell(state)
        next = state
      } else if (act.type === "hint") {
        sudoku.hint(state)
        next = state
      } else if (act.type === "selectNumber") {
        sudoku.selectNumber(state, act.num)
        next = state
      }
      const events = []
      if (next && next.isGameOver) {
        events.push({ type: "sudoku.complete", hintCount: next.hintCount || 0 })
      }
      return { state: next, events: events }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    isOver: function (state) { return !!state.isGameOver },
    isWin: function (state) { return !!state.isGameOver }
  },

  match3: {
    init: function (opts) {
      const o = opts || {}
      // createGameState(level, earnedStars, unlockedChapters)
      return { state: match3.createGameState(o.level || 1, o.stars || {}, o.unlocked || undefined) }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "swap" && act.pos1 && act.pos2) {
        // doSwap(board, pos1, pos2) —— pos 是 "row,col" 字符串
        match3.doSwap(state.board, act.pos1, act.pos2)
        const events = []
        if (isMatch3Over(state)) events.push({ type: "match3.complete", stars: state.stars || 0 })
        return { state: state, events: events }
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    // match3 的 state 没有 completed 字段，结束状态是 status（playing | won | lost）
    isOver: function (state) { return isMatch3Over(state) },
    isWin: function (state) { return state.status === "won" }
  }
}

module.exports = { ADAPTERS: ADAPTERS, getAdapter: getAdapter }
