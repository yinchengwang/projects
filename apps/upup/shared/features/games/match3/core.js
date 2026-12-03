"use strict"
/**
 * games/match3/core.js —— 三消逻辑核（零 DOM）
 *
 * 照 game2048 范式注入 engine + adapter。真实 match3 引擎的 move 只做原子交换，
 * 完整回合（匹配 → 消除计分 → 下落 → 判胜负 → 扣步数）写在页面层；
 * 本核把这套回合逻辑收到 core，引擎仍只提供原子操作：
 *   isValidSwap(board,p1,p2) / doSwap(board,p1,p2) / findMatches(board) /
 *   calculateScore(n,combo) / dropGems(board) / checkGoalsComplete(state) /
 *   calculateStars(...) / getChapterByLevel / getLevelConfig。
 * 真实 state 字段是 board/moves/score/goals/status/stars（status 由本核维护）。
 * 判定胜负优先 adapter.isWin / adapter.isOver（不用 match3.complete 事件——
 * 引擎 move 不推进回合，事件几乎不会自然触发）。
 * vm 对外字段：cells/moves/score/goals/status/won/over/stars/level/chapterName/levelTypeName。
 */

/**
 * @param {{engine: object, adapter: object}} opts
 * @returns {{start: Function, swap: Function, retry: Function, view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.engine || !options.adapter) throw new Error("match3 核心需要注入 engine 与 adapter")
  const engine = options.engine
  const adapter = options.adapter
  let game = null
  const state = { game: game, status: "ready", level: 1, selected: "" }

  function sync () { game = state.game }

  /** 把 9x9 board 拍平成 81 格（同源页面 buildCells） */
  function buildCells () {
    const board = (game && game.board) || []
    const elements = engine.ELEMENT_INFO || {}
    const obstacles = engine.OBSTACLE_INFO || {}
    const colors = engine.GEM_COLORS || {}
    const out = []
    board.forEach(function (row, r) {
      row.forEach(function (cell, c) {
        const el = cell.element && elements[cell.element]
        const ob = cell.obstacle && obstacles[cell.obstacle]
        const color = colors[cell.gem]
        out.push({
          pos: r + "," + c, row: r, col: c,
          gem: cell.gem,
          hasGem: cell.gem !== null && cell.gem !== undefined,
          elementEmoji: el ? el.emoji : "",
          obstacleEmoji: ob ? ob.emoji : "",
          bg: color ? color.primary : ""
        })
      })
    })
    return out
  }

  function view () {
    const config = engine.getLevelConfig ? engine.getLevelConfig(state.level) : {}
    const chapter = engine.getChapterByLevel ? engine.getChapterByLevel(state.level) : null
    const goals = ((game && game.goals) || []).map(function (g) {
      const meta = (engine.ELEMENT_INFO || {})[g.type]
      return {
        type: g.type, current: g.current || 0, target: g.target || 0,
        emoji: g.type === "score" ? "⭐" : (meta ? meta.emoji : "❓")
      }
    })
    const typeInfo = engine.LEVEL_TYPE_INFO ? engine.LEVEL_TYPE_INFO[config.type] : null
    return {
      status: state.status,
      level: state.level,
      chapterName: chapter ? chapter.name : "",
      levelTypeName: typeInfo && typeInfo.name ? typeInfo.name : "",
      cells: buildCells(),
      moves: Number((game && game.moves) || 0),
      maxMoves: Number((game && game.maxMoves) || 0),
      score: adapter.score(game || {}),
      goals: goals,
      stars: Number((game && game.stars) || 0),
      won: adapter.isWin(game || {}),
      over: adapter.isOver(game || {}),
      targetScore: config.targetScore || 0,
      selected: state.selected
    }
  }

  /** 判胜负：目标达成 / 适配器判胜 → won；步数用尽 → lost */
  function settle () {
    const won = (engine.checkGoalsComplete ? engine.checkGoalsComplete(game) : false) ||
      adapter.isWin(game)
    if (won) {
      state.status = "won"
      game.status = "won"
      if (engine.calculateStars) {
        game.stars = engine.calculateStars(
          Number(game.score) || 0, Number((view().targetScore) || 0),
          Number(game.moves) || 0, Number(game.maxMoves) || 1
        )
      }
    } else if (Number(game.moves) <= 0 || adapter.isOver(game)) {
      state.status = "lost"
      game.status = "lost"
    }
    return view()
  }

  function start (level, earnedStars, unlockedChapters) {
    state.level = Number(level) || 1
    state.game = engine.createGameState(
      state.level, earnedStars || {}, unlockedChapters || undefined
    )
    state.status = "playing"
    state.selected = ""
    sync()
    return view()
  }

  /**
   * 同步目标进度（同源页面 applyRemoval 的口径）：
   * score 类 current 取当前分数，元素类取 collected[type] 的累计收集数。
   */
  function syncGoals () {
    if (!game || !Array.isArray(game.goals)) return
    const collected = game.collected || {}
    game.goals.forEach(function (g) {
      if (g.type === "score") g.current = Number(game.score) || 0
      else g.current = Number(collected[g.type]) || 0
    })
  }

  /**
   * 交换两格并完成一个回合。
   * @param {string} pos1 "row,col"
   * @param {string} pos2 "row,col"
   */
  function swap (pos1, pos2) {
    if (state.status !== "playing" || !game) return view()
    if (!engine.isValidSwap(game.board, pos1, pos2)) return view()
    engine.doSwap(game.board, pos1, pos2)

    // 连锁结算，最多 64 次（同源页面 resolveMatches 的 guard）；
    // 每轮消除后同步目标，按 combo 计分，再下落找下一轮匹配。
    let current = engine.findMatches(game.board) || []
    for (let combo = 1; combo <= 64 && current.length > 0; combo++) {
      const positions = new Set()
      current.forEach(function (m) { (m.cells || []).forEach(function (p) { positions.add(p) }) })
      if (engine.analyzeMatchShape) {
        const shape = engine.analyzeMatchShape(current)
        let special = null
        let specialPos = null
        if (shape.line5 && shape.line5.length) {
          special = engine.SpecialType && engine.SpecialType.RAINBOW
          specialPos = shape.line5[0]
        } else if (shape.intersections && shape.intersections.length) {
          special = engine.SpecialType && engine.SpecialType.BOMB
          specialPos = shape.intersections[0]
        } else if (shape.line4 && shape.line4.length) {
          special = engine.SpecialType && engine.SpecialType.ROW_CLEAR
          specialPos = shape.line4[0]
        }
        if (special && specialPos && engine.triggerSpecial) {
          engine.triggerSpecial(game.board, specialPos, special).forEach(function (p) { positions.add(p) })
        }
      }
      positions.forEach(function (pos) {
        const parts = String(pos).split(",").map(Number)
        const cell = game.board[parts[0]] && game.board[parts[0]][parts[1]]
        if (!cell) return
        if (cell.element) {
          game.collected = game.collected || {}
          game.collected[cell.element] = (Number(game.collected[cell.element]) || 0) + 1
          cell.element = null
        }
        cell.gem = null
        cell.special = null
      })
      syncGoals()
      const gain = engine.calculateScore ? engine.calculateScore(positions.size, combo) : positions.size * 10
      game.score = (Number(game.score) || 0) + gain
      syncGoals()
      if (engine.dropGems) engine.dropGems(game.board)
      current = engine.findMatches(game.board) || []
    }
    game.moves = Math.max(0, (Number(game.moves) || 0) - 1)
    state.selected = ""
    sync()
    return settle()
  }

  function retry () { return start(state.level) }

  return { start: start, swap: swap, retry: retry, view: view, state: state }
}

module.exports = { create: create }
