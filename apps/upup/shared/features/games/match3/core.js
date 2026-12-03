"use strict"
/**
 * games/match3/core.js —— 三消逻辑核（零 DOM）
 *
 * 照 game2048 范式注入 engine + adapter。真实 match3 引擎的 move 只做原子交换，
 * 完整回合（匹配 → 消除计分 → 下落 → 判胜负 → 扣步数）写在页面层；
 * 本核把这套回合逻辑收到 core，引擎仍只提供原子操作：
 *   isValidSwap(board,p1,p2) / doSwap(board,p1,p2) / findMatches(board) /
 *   calculateScore(n,combo) / dropGems(board) / checkGoalsComplete(state) /
 *   damageObstacle(cell,n) / isObstacleDestroyed(cell) / clearObstacle(cell) /
 *   updateSnails(state) / calculateStars(...) / getChapterByLevel / getLevelConfig。
 * 回合结算按源页面口径补齐三块：无效交换回弹（不扣步）、障碍物伤害、蜗牛推进。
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

  /** 判胜负：蜗牛落出 / 步数用尽 → lost；目标达成 → won（同源页面 afterTurn 的判定顺序） */
  function settle () {
    // 每步推进蜗牛，落出棋盘的格子清掉宝石（同源页面 afterTurn）
    const snailResult = engine.updateSnails ? engine.updateSnails(game) : null
    if (snailResult && Array.isArray(snailResult.snailRemoved)) {
      const board = game.board
      const size = Number(engine.BOARD_SIZE) || board.length
      snailResult.snailRemoved.forEach(function (pos) {
        const p = String(pos).split(",").map(Number)
        if (p[0] >= 0 && p[0] < size && board[p[0]]) board[p[0]][p[1]].gem = null
      })
    }
    const snailOver = !!(snailResult && snailResult.gameOver)
    const goalsDone = (engine.checkGoalsComplete ? engine.checkGoalsComplete(game) : false) ||
      adapter.isWin(game)
    // 源页面先判失败（蜗牛 / 步数）再判通关 —— 顺序反了会把「蜗牛已跑掉」记成通关
    if (snailOver || Number(game.moves) <= 0 || adapter.isOver(game)) {
      state.status = "lost"
      game.status = "lost"
    } else if (goalsDone) {
      state.status = "won"
      game.status = "won"
      if (engine.calculateStars) {
        game.stars = engine.calculateStars(
          Number(game.score) || 0, Number((view().targetScore) || 0),
          Number(game.moves) || 0, Number(game.maxMoves) || 1
        )
      }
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
   * 执行一次消除（同源页面 applyRemoval）：
   * 收集特殊元素 → 伤害障碍物（未破则宝石不消）→ 触发特效 → 清宝石。
   * @param {Set<string>} positions 被消除的位置集合
   */
  function applyRemoval (positions) {
    const board = game.board
    positions.forEach(function (pos) {
      const parts = String(pos).split(",").map(Number)
      const cell = board[parts[0]] && board[parts[0]][parts[1]]
      if (!cell) return
      // 特殊元素收集
      if (cell.element) {
        game.collected = game.collected || {}
        game.collected[cell.element] = (Number(game.collected[cell.element]) || 0) + 1
        cell.element = null
      }
      // 障碍物伤害：打一下，破了才清掉；没破则宝石不消（同源页面口径）
      if (cell.obstacle) {
        if (engine.damageObstacle) engine.damageObstacle(cell, 1)
        if (engine.isObstacleDestroyed && engine.isObstacleDestroyed(cell)) {
          if (engine.clearObstacle) engine.clearObstacle(cell)
        }
        return
      }
      // 特效宝石触发
      if (cell.special && engine.triggerSpecial) {
        engine.triggerSpecial(board, pos, cell.special).forEach(function (p2) {
          const q = String(p2).split(",").map(Number)
          const other = board[q[0]] && board[q[0]][q[1]]
          if (other && other.gem !== null && other.gem !== undefined) other.gem = null
        })
      }
      cell.gem = null
      cell.special = null
    })
    // 同步目标进度（同源页面在 applyRemoval 末尾同步）
    syncGoals()
  }

  /**
   * 交换两格并完成一个回合。
   * 无匹配 → 把交换换回来且不扣步数（同源页面 attemptSwap）；
   * 有匹配 → 连锁消除、计分、下落，再扣一步并结算。
   * @param {string} pos1 "row,col"
   * @param {string} pos2 "row,col"
   */
  function swap (pos1, pos2) {
    if (state.status !== "playing" || !game) return view()
    if (!engine.isValidSwap(game.board, pos1, pos2)) return view()
    engine.doSwap(game.board, pos1, pos2)

    // 连锁结算，最多 64 次（同源页面 resolveMatches 的 guard）
    let current = engine.findMatches(game.board) || []
    if (current.length === 0) {
      // 无效交换：换回去、不扣步数、棋盘恢复原状
      engine.doSwap(game.board, pos1, pos2)
      state.selected = ""
      sync()
      return view()
    }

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
      applyRemoval(positions)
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
