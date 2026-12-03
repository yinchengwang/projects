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
 * 章节 / 关卡：源页面是「每章 10 关」，难度由关卡号递进（1-3 简单 / 4-6 中等 /
 * 7-10 困难），本核用 chapter / level 记住位置，供页面把星级写回对应存档。
 * 星级按源页面 calcStars 的实现口径：hintCount 是**剩余**提示次数，越多星越高
 * （页面注释「0 次提示 3 星」与实现不符，以实现为准）。
 * vm 对外字段保持简报口径：cells / cursor / selected / emptyCount / hintCount /
 * status / won / over / score / stars / chapter / level。
 */

/**
 * @param {{engine: object, adapter: object, bestScore?: number}} opts
 * @returns {{start: Function, startLevel: Function, place: Function, erase: Function,
 *            moveCursor: Function, setCursor: Function, select: Function, hint: Function,
 *            view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.engine || !options.adapter) throw new Error("sudoku 核心需要注入 engine 与 adapter")
  const engine = options.engine
  const adapter = options.adapter
  let game = engine.createInitialState(0)
  const state = { game: game, status: "ready", chapter: 1, level: 1 }

  function sync () { game = state.game }

  /** 星级（源页面 calcStars 口径：剩余提示次数 ≥3 → 3 星，≥2 → 2 星，否则 1 星） */
  function calcStars () {
    const hints = Number((game && game.hintCount) || 0)
    if (hints >= 3) return 3
    if (hints >= 2) return 2
    return 1
  }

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
    const won = adapter.isWin(game)
    return {
      status: state.status,
      cells: cells,
      cursorRow: Number(game.cursorRow) || 0,
      cursorCol: Number(game.cursorCol) || 0,
      selected: Number(game.selectedNumber) || 1,
      emptyCount: Number(game.emptyCount) || 0,
      hintCount: Number(game.hintCount) || 0,
      difficulty: Number(game.difficulty) || 0,
      // 章节 / 关卡：页面按这两个值把星级写回对应存档（写死 1,1 会让第 1 章第 1 关
      // 永久占住所有星，后面 9 关永远解锁不了）。
      chapter: Number(state.chapter) || 1,
      level: Number(state.level) || 1,
      // 未通关时为 0，页面守卫是 `vm.won && vm.stars !== undefined`，
      // 缺字段会让通关星级永远写不回去。
      stars: won ? calcStars() : 0,
      score: adapter.score(game),
      best: Number(options.bestScore) || 0,
      won: won,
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

  function start (difficulty, chapter, level) {
    const d = difficulty === undefined || difficulty === null ? 0 : Number(difficulty)
    // chapter / level 省略时保持上一次的定位（默认第 1 章第 1 关）
    if (chapter !== undefined && chapter !== null) state.chapter = Number(chapter) || 1
    if (level !== undefined && level !== null) state.level = Number(level) || 1
    state.game = engine.createInitialState(d)
    state.status = "playing"
    sync()
    return view()
  }

  /** 按章节-关卡开局：难度随关卡递进（同源页面 onLevelTap 的口径） */
  function startLevel (chapter, level) {
    const ch = Number(chapter) || 1
    const lv = Number(level) || 1
    const difficulty = lv <= 3 ? 0 : lv <= 6 ? 1 : 2
    return start(difficulty, ch, lv)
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
    start: start, startLevel: startLevel, place: place, erase: erase,
    moveCursor: moveCursor, setCursor: setCursor, select: select, hint: hint,
    view: view, state: state
  }
}

module.exports = { create: create }
