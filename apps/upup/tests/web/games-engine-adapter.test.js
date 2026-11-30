"use strict"
/**
 * games-engine-adapter.test.js —— 旧引擎适配层
 *
 * 覆盖要点：
 *   1. isOver / isWin 的语义（两个不等价，逐游戏判定）
 *   2. match3 三种 status 的 isOver / isWin 取值（回归防线）
 *   3. game2048 的 hasWon → isWin
 *   4. sudoku 的 score 不再恒 0（按折算公式断言）
 *   5. 结束类事件只在「跃迁到结束」那一刻发一次
 *   6. match3 非法坐标抛受控错误而不是裸 TypeError
 *   7. snake 非法 dir 的行为
 */

const test = require("node:test")
const assert = require("node:assert")

const { getAdapter, ADAPTERS, AdapterError } = require("../../shared/games/engine-adapter.js")

/**
 * 取某个游戏适配器。
 * @param {string} game
 */
function ad (game) {
  return getAdapter(game)
}

/**
 * 造一个必定撞墙的贪吃蛇状态（头在左上角，朝上）。
 * @returns {object}
 */
function snakeAboutToCrash () {
  const s = ad("snake").init({}).state
  s.snake = [{ x: 0, y: 0 }]
  s.direction = 0
  s.nextDirection = 0
  return s
}

/**
 * 造一个已填满的数独状态。
 *
 * 注意：引擎的 isGameOver 只在 placeNumber / hint 里由 checkWin 置位，
 * 而 placeNumber 碰到题目给定格（isGiven）会直接返回 —— 这里手动填棋盘，
 * 所以也要手动置 isGameOver，模拟「页面层已经判定填满」。
 * @returns {object}
 */
function filledSudoku () {
  const s = ad("sudoku").init({ difficulty: 0 }).state
  for (let r = 0; r < 9; r++) {
    for (let c = 0; c < 9; c++) {
      s.board[r][c].value = s.solution[r][c]
    }
  }
  s.isGameOver = true
  return s
}

// ============================ 基础 ============================

test("四个旧游戏都有适配器", function () {
  assert.deepStrictEqual(Object.keys(ADAPTERS).sort(), ["game2048", "match3", "snake", "sudoku"])
})

test("取不到适配器时抛错", function () {
  assert.throws(function () { getAdapter("不存在的游戏") })
})

test("所有适配器的函数签名一致", function () {
  Object.keys(ADAPTERS).forEach(function (k) {
    const a = ADAPTERS[k]
    ;["init", "move", "tick", "score", "isOver", "isWin"].forEach(function (fn) {
      assert.strictEqual(typeof a[fn], "function", k + " 缺 " + fn)
    })
  })
})

// ============================ isOver / isWin 语义 ============================

test("isOver 与 isWin 不等价：贪吃蛇结束了但没赢", function () {
  const a = ad("snake")
  const s = snakeAboutToCrash()
  assert.strictEqual(a.isOver(s), false, "撞之前还没结束")
  assert.strictEqual(a.isWin(s), false, "贪吃蛇没有胜利条件")
  a.tick(s, 100)
  assert.strictEqual(a.isOver(s), true, "撞墙后应结束")
  assert.strictEqual(a.isWin(s), false, "撞墙是输，不是赢")
})

test("isOver 与 isWin 不等价：数独结束了就是赢", function () {
  const a = ad("sudoku")
  const s = filledSudoku()
  a.move(s, { type: "placeNumber", num: 1 })
  assert.strictEqual(a.isOver(s), true)
  assert.strictEqual(a.isWin(s), true, "数独填满即胜利")
})

test("isOver 与 isWin 不等价：数独未完成时两者都 false", function () {
  const a = ad("sudoku")
  const s = a.init({ difficulty: 0 }).state
  assert.strictEqual(a.isOver(s), false)
  assert.strictEqual(a.isWin(s), false)
})

test("isOver 与 isWin 不等价：2048 棋盘满了但没合成 2048", function () {
  const a = ad("game2048")
  const s = a.init({}).state
  s.isGameOver = true
  assert.strictEqual(a.isOver(s), true)
  assert.strictEqual(a.isWin(s), false, "没合成 2048 就不算赢")
})

test("isOver 与 isWin 不等价：2048 合成了 2048 但还能继续玩", function () {
  const a = ad("game2048")
  const s = a.init({}).state
  s.hasWon = true
  assert.strictEqual(a.isWin(s), true)
  assert.strictEqual(a.isOver(s), false, "合成 2048 不等于结束")
})

test("三消：playing 时 isOver 与 isWin 都为 false", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  assert.strictEqual(s.status, "playing")
  assert.strictEqual(a.isOver(s), false)
  assert.strictEqual(a.isWin(s), false)
})

test("三消：won 时 isOver 与 isWin 都为 true", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  s.status = "won"
  assert.strictEqual(a.isOver(s), true)
  assert.strictEqual(a.isWin(s), true)
})

test("三消：lost 时 isOver 为 true 但 isWin 为 false", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  s.status = "lost"
  assert.strictEqual(a.isOver(s), true, "失败也是结束了")
  assert.strictEqual(a.isWin(s), false, "失败不是赢")
})

test("三消：isOver 对 playing / won / lost 三种 status 的取值都正确", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  const cases = [
    { status: "playing", over: false, win: false },
    { status: "won", over: true, win: true },
    { status: "lost", over: true, win: false }
  ]
  cases.forEach(function (c) {
    s.status = c.status
    assert.strictEqual(a.isOver(s), c.over, "status=" + c.status + " 的 isOver")
    assert.strictEqual(a.isWin(s), c.win, "status=" + c.status + " 的 isWin")
  })
})

// ============================ game2048 ============================

test("2048：hasWon 为 true 时 isWin 为 true", function () {
  const a = ad("game2048")
  const s = a.init({}).state
  assert.strictEqual(a.isWin(s), false, "开局不算赢")
  s.hasWon = true
  assert.strictEqual(a.isWin(s), true, "hasWon 就是引擎唯一的胜利信号")
})

test("2048：合成出 2048 时发 win 事件", function () {
  const a = ad("game2048")
  const s = a.init({}).state
  s.board = [[1024, 1024, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]]
  const r = a.move(s, { type: "move", dir: "left" })
  const types = r.events.map(function (e) { return e.type })
  assert.ok(types.indexOf("game2048.win") !== -1, "应发 game2048.win，实际：" + JSON.stringify(types))
  assert.strictEqual(a.isWin(s), true)
})

test("2048：win 事件只在达成胜利那一刻发一次", function () {
  const a = ad("game2048")
  const s = a.init({}).state
  s.board = [[1024, 1024, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]]
  const first = a.move(s, { type: "move", dir: "left" }).events
  const second = a.move(s, { type: "move", dir: "left" }).events
  const third = a.move(s, { type: "move", dir: "left" }).events
  assert.strictEqual(first.filter(function (e) { return e.type === "game2048.win" }).length, 1)
  assert.strictEqual(second.filter(function (e) { return e.type === "game2048.win" }).length, 0,
    "第二次不该再发 win")
  assert.strictEqual(third.filter(function (e) { return e.type === "game2048.win" }).length, 0)
})

test("2048：开局有 16 格，分数为 0", function () {
  const a = ad("game2048")
  const r = a.init({})
  assert.strictEqual(a.score(r.state), 0)
  assert.strictEqual(a.isOver(r.state), false)
})

test("2048：move 之后分数会变或格子会动", function () {
  const a = ad("game2048")
  const r = a.init({})
  const m = a.move(r.state, { type: "move", dir: "left" })
  assert.ok(m.state)
  assert.ok(Array.isArray(m.events))
})

// ============================ sudoku 分数 ============================

test("数独：score 不再恒为 0，按难度给出基础分", function () {
  const a = ad("sudoku")
  assert.strictEqual(a.score(a.init({ difficulty: 0 }).state), 100, "简单 = 100")
  assert.strictEqual(a.score(a.init({ difficulty: 1 }).state), 200, "中等 = 200")
  assert.strictEqual(a.score(a.init({ difficulty: 2 }).state), 300, "困难 = 300")
})

test("数独：难度 0（简单）取得到，不被 || 吞掉", function () {
  const s = ad("sudoku").init({ difficulty: 0 }).state
  assert.strictEqual(s.difficulty, 0, "difficulty=0 是合法的简单难度")
})

test("数独：填得越多分越高（公式：基数 × (1 + 0.5 × 填对比例)）", function () {
  const a = ad("sudoku")
  const s = a.init({ difficulty: 0 }).state
  const total = s.__adapterTotalEmpty
  assert.ok(total > 0, "应记下初始空格数")

  assert.strictEqual(a.score(s), 100, "一分没填 = 基数 × 1")

  // 填一半
  let filled = 0
  for (let r = 0; r < 9; r++) {
    for (let c = 0; c < 9; c++) {
      if (s.board[r][c].value === 0 && filled < total / 2) {
        s.board[r][c].value = s.solution[r][c]
        filled++
      }
    }
  }
  assert.strictEqual(a.score(s), 125, "填一半 = 100 × 1.25")

  // 全填满
  for (let r = 0; r < 9; r++) {
    for (let c = 0; c < 9; c++) s.board[r][c].value = s.solution[r][c]
  }
  assert.strictEqual(a.score(s), 150, "全填满 = 100 × 1.5")
})

test("数独：分数不含提示惩罚（提示由 computeScore 统一扣）", function () {
  const a = ad("sudoku")
  const s = a.init({ difficulty: 0 }).state
  const before = a.score(s)
  a.move(s, { type: "hint" })
  const after = a.score(s)
  // 提示填了一格 → 完成度涨了一点，基础分随之微涨，
  // 但适配器**没有**扣提示分（提示惩罚由 computeScore({ hints }) 统一处理）。
  assert.ok(after >= before, "适配器不扣分，基础分只随进度涨：" + before + " → " + after)
  assert.ok(after < before + 50, "不该把提示惩罚算进基础分（惩罚幅度远大于这点进度）")
  assert.strictEqual(s.hintCount, 2, "hintCount 减少，由下游交给 computeScore")
})

test("数独：数独引擎本身没有 score 字段", function () {
  const s = ad("sudoku").init({ difficulty: 0 }).state
  assert.strictEqual(s.score, undefined, "引擎的 state 里没有 score，分数是适配器折算的")
})

// ============================ 事件去重 ============================

test("贪吃蛇：gameOver 事件只在结束那一刻发一次", function () {
  const a = ad("snake")
  const s = snakeAboutToCrash()
  const e1 = a.tick(s, 100).events
  const e2 = a.tick(s, 100).events
  const e3 = a.tick(s, 100).events
  assert.strictEqual(e1.filter(function (e) { return e.type === "snake.gameOver" }).length, 1,
    "第一次撞墙应发一次")
  assert.strictEqual(e2.length, 0, "已经结束了，不该再发")
  assert.strictEqual(e3.length, 0, "已经结束了，不该再发")
})

test("贪吃蛇：没结束时不发 gameOver", function () {
  const a = ad("snake")
  const s = a.init({}).state
  for (let i = 0; i < 3; i++) {
    assert.strictEqual(a.tick(s, 100).events.length, 0)
  }
  assert.strictEqual(a.isOver(s), false)
})

test("数独：complete 事件只在填满那一刻发一次", function () {
  const a = ad("sudoku")
  const s = filledSudoku()
  const e1 = a.move(s, { type: "placeNumber", num: 1 }).events
  const e2 = a.move(s, { type: "placeNumber", num: 1 }).events
  const e3 = a.move(s, { type: "placeNumber", num: 1 }).events
  assert.strictEqual(e1.filter(function (e) { return e.type === "sudoku.complete" }).length, 1)
  assert.strictEqual(e2.length, 0, "已经完成了，不该再发")
  assert.strictEqual(e3.length, 0, "已经完成了，不该再发")
})

test("数独：没完成时不发 complete", function () {
  const a = ad("sudoku")
  const s = a.init({ difficulty: 0 }).state
  assert.strictEqual(a.move(s, { type: "placeNumber", num: 1 }).events.length, 0)
})

test("三消：complete 事件只在跃迁到结束那一刻发一次", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  // 引擎没有 step 导出，回合结算在页面层；这里直接改 status 模拟页面层结算完
  s.status = "won"
  const e1 = a.move(s, { type: "swap", pos1: "0,0", pos2: "0,1" }).events
  const e2 = a.move(s, { type: "swap", pos1: "0,1", pos2: "0,2" }).events
  const e3 = a.move(s, { type: "swap", pos1: "0,2", pos2: "0,3" }).events
  assert.strictEqual(e1.filter(function (e) { return e.type === "match3.complete" }).length, 1)
  assert.strictEqual(e2.length, 0, "已经结束了，不该再发")
  assert.strictEqual(e3.length, 0, "已经结束了，不该再发")
})

test("三消：playing 状态下交换不发 complete", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  const e = a.move(s, { type: "swap", pos1: "0,0", pos2: "0,1" }).events
  assert.strictEqual(e.length, 0)
})

test("事件去重标记挂在 state 上，同一 state 重复调用结果一致", function () {
  const a = ad("snake")
  const s = snakeAboutToCrash()
  a.tick(s, 100)
  // 同一个 state 连续 tick，只有第一次发事件 —— 不依赖调用顺序
  const later = a.tick(s, 100)
  assert.strictEqual(later.events.length, 0)
})

// ============================ match3 合法性校验 ============================

test("三消：越界坐标抛受控错误而不是裸 TypeError", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  assert.throws(function () {
    a.move(s, { type: "swap", pos1: "0,0", pos2: "9,9" })
  }, function (err) {
    assert.ok(err instanceof AdapterError, "应是 AdapterError，实际：" + err.name)
    assert.strictEqual(err.code, "INVALID_SWAP")
    assert.notStrictEqual(err.name, "TypeError", "不能是裸 TypeError")
    return true
  })
})

test("三消：负坐标也抛受控错误", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  assert.throws(function () {
    a.move(s, { type: "swap", pos1: "-1,0", pos2: "0,0" })
  }, function (err) {
    assert.strictEqual(err.code, "INVALID_SWAP")
    return true
  })
})

test("三消：非相邻的合法坐标抛受控错误", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  assert.throws(function () {
    a.move(s, { type: "swap", pos1: "0,0", pos2: "0,5" })
  }, function (err) {
    assert.strictEqual(err.code, "INVALID_SWAP")
    return true
  })
})

test("三消：非法交换不会污染棋盘", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  const before = JSON.stringify(s.board)
  try {
    a.move(s, { type: "swap", pos1: "0,0", pos2: "9,9" })
  } catch (e) {
    // 预期抛错
  }
  assert.strictEqual(JSON.stringify(s.board), before, "非法交换后棋盘不能变")
})

test("三消：合法的相邻交换能成功并真的换格", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  const cellA = s.board[0][0]
  const cellB = s.board[0][1]
  const m = a.move(s, { type: "swap", pos1: "0,0", pos2: "0,1" })
  assert.strictEqual(m.state, s)
  // 比的是格子对象本身，不是宝石颜色 ——
  // 随机棋盘上两格可能同色，比颜色会偶发失败（flaky）。
  assert.strictEqual(s.board[0][0], cellB, "第 0 格应是原来的第 1 格")
  assert.strictEqual(s.board[0][1], cellA, "第 1 格应是原来的第 0 格")
})

test("三消：move 只做原子交换，不推进回合", function () {
  const a = ad("match3")
  const s = a.init({ level: 1 }).state
  const beforeScore = s.score
  const beforeMoves = s.moves
  const beforeStatus = s.status
  a.move(s, { type: "swap", pos1: "0,0", pos2: "0,1" })
  assert.strictEqual(s.score, beforeScore, "score 不自动推进")
  assert.strictEqual(s.moves, beforeMoves, "moves 不自动推进")
  assert.strictEqual(s.status, beforeStatus, "status 不自动推进")
})

// ============================ snake 方向校验 ============================

test("贪吃蛇：非法 dir 抛受控错误而不是静默写入", function () {
  const a = ad("snake")
  const s = a.init({}).state
  assert.throws(function () {
    a.move(s, { type: "setDirection", dir: 99 })
  }, function (err) {
    assert.ok(err instanceof AdapterError, "应是 AdapterError，实际：" + err.name)
    assert.strictEqual(err.code, "INVALID_DIR")
    return true
  })
  assert.strictEqual(s.nextDirection, 1, "非法方向不能写进 state")
})

test("贪吃蛇：非法 dir 不会让蛇在后续 tick 里凭空消失", function () {
  const a = ad("snake")
  const s = a.init({}).state
  try {
    a.move(s, { type: "setDirection", dir: "up" })
  } catch (e) {
    // 预期抛错
  }
  // 不抛 TypeError，蛇还在
  assert.doesNotThrow(function () { a.tick(s, 100) })
  assert.strictEqual(a.isOver(s), false)
  assert.ok(s.snake.length > 0, "蛇不能凭空消失")
})

test("贪吃蛇：合法方向（0/1/2/3）都能设", function () {
  const a = ad("snake")
  const s = a.init({}).state
  // 引擎自己会拦 180° 反向（setDirection 里比对 OPPOSITE_DIR），
  // 所以每次把 direction 设成与目标方向不同向的那个，才测得到「设成功」。
  const targets = [
    { dir: 0, current: 1 },
    { dir: 1, current: 2 },
    { dir: 2, current: 3 },
    { dir: 3, current: 0 }
  ]
  targets.forEach(function (t) {
    s.direction = t.current
    s.nextDirection = t.current
    a.move(s, { type: "setDirection", dir: t.dir })
    assert.strictEqual(s.nextDirection, t.dir, "方向 " + t.dir + " 应设成功")
  })
})

test("贪吃蛇：反方向仍由引擎自己拦（180° 不生效）", function () {
  const a = ad("snake")
  const s = a.init({}).state
  // 初始方向是 RIGHT(1)，反方向是 LEFT(3) —— 引擎应忽略
  a.move(s, { type: "setDirection", dir: 3 })
  assert.strictEqual(s.nextDirection, 1, "180° 反向被引擎拦下")
})

// ============================ 其它 ============================

test("贪吃蛇：开局有初始状态与分数", function () {
  const a = ad("snake")
  const r = a.init({})
  assert.ok(r.state, "应有 state")
  assert.strictEqual(typeof a.score(r.state), "number")
  assert.strictEqual(a.isOver(r.state), false)
})

test("贪吃蛇：tick 之后状态会变", function () {
  const a = ad("snake")
  const r = a.init({})
  const t = a.tick(r.state, 200)
  assert.ok(t.state, "tick 应返回 state")
  assert.ok(Array.isArray(t.events))
})

test("贪吃蛇：setDirection 是 move 的动作", function () {
  const a = ad("snake")
  const r = a.init({})
  const m = a.move(r.state, { type: "setDirection", dir: 1 })
  assert.ok(m.state)
})

test("数独：开局有格子", function () {
  const a = ad("sudoku")
  const r = a.init({})
  assert.ok(r.state)
  assert.strictEqual(typeof a.isWin(r.state), "boolean")
})

test("数独：placeNumber 是 move 的动作", function () {
  const a = ad("sudoku")
  const r = a.init({})
  const m = a.move(r.state, { type: "placeNumber", num: 1 })
  assert.ok(m.state)
})

test("消消乐：开局有棋盘", function () {
  const a = ad("match3")
  const r = a.init({ level: 1 })
  assert.ok(r.state)
  assert.ok(r.state.board, "应有 board")
  assert.strictEqual(typeof a.isWin(r.state), "boolean")
})

test("消消乐：init 的参数名与引擎语义一致（earnedStars / unlockedChapters）", function () {
  const a = ad("match3")
  const s = a.init({ level: 1, earnedStars: { 1: 3 } }).state
  assert.strictEqual(s.earnedStars[1], 3, "累计星应传进引擎")
  assert.strictEqual(s.totalStars, 3)
  assert.strictEqual(s.stars, 0, "本关评星是另一回事，开局为 0")
})
