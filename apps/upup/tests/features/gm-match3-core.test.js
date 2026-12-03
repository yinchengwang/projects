"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const match3 = require("../../shared/games/match3.js")
const adapter = require("../../shared/games/engine-adapter.js")

function load (opts) { return harness.loadCore("shared/features/games/match3").create(opts) }

/** 可控引擎桩：按真实 match3 的「move 只做原子交换、不推进回合」语义 */
function fakeEngine (cfg) {
  const c = cfg || {}
  const board = []
  for (let r = 0; r < 9; r++) {
    const row = []
    for (let col = 0; col < 9; col++) {
      row.push({ gem: (r + col) % 6, special: null, obstacle: null, element: null, obstacleHp: 0, locked: false })
    }
    board.push(row)
  }
  const state = {
    level: 1, chapter: 1, board, moves: 25, maxMoves: 25,
    score: 0, collected: {}, goals: [{ type: "score", target: 1000, current: 0 }],
    status: "playing", stars: 0, snails: [], unlockedChapters: new Set([1]),
    earnedStars: {}, totalStars: 0
  }
  return {
    calls: [],
    createGameState: function (level) { this.calls.push(["init", level]); return Object.assign({}, state, { level: level }) },
    isValidSwap: function () { return c.invalidSwap !== true },
    doSwap: function (b, p1, p2) { this.calls.push(["swap", p1, p2]) },
    findMatches: function () { return c.matches || [] },
    calculateScore: function (n, combo) { return n * 10 },
    dropGems: function () { this.calls.push(["drop"]) },
    getChapterByLevel: function (lv) { return match3.getChapterByLevel(lv) },
    getLevelConfig: function (lv) { return match3.getLevelConfig(lv) },
    LEVEL_TYPE_INFO: match3.LEVEL_TYPE_INFO,
    SpecialType: match3.SpecialType,
    analyzeMatchShape: match3.analyzeMatchShape,
    triggerSpecial: function () { return [] },
    checkGoalsComplete: function (state) {
      if (c.winOnSwap) return true
      return state.goals.every(function (g) { return Number(g.current) >= Number(g.target) })
    },
    calculateStars: function () { return 3 }
  }
}

test("create() 初始 status=ready，缺 engine/adapter 抛中文错误", function () {
  const core = load({ engine: match3, adapter: adapter.getAdapter("match3") })
  assert.equal(core.view().status, "ready")
  assert.throws(function () { load({ adapter: adapter.getAdapter("match3") }) }, /match3 核心需要注入 engine 与 adapter/)
  assert.throws(function () { load({ engine: match3 }) }, /match3 核心需要注入 engine 与 adapter/)
})

test("start(level) 用真实引擎状态初始化：cells=81、moves/score/goals 映射", function () {
  const core = load({ engine: fakeEngine(), adapter: adapter.getAdapter("match3") })
  const vm = core.start(1)
  assert.equal(vm.status, "playing")
  assert.equal(vm.cells.length, 81)
  assert.equal(vm.moves, 25)
  assert.equal(vm.score, 0)
  assert.equal(vm.goals.length, 1)
  assert.equal(vm.level, 1)
})

test("swap 走真实 doSwap；无匹配时只扣一步、状态保持 playing", function () {
  const engine = fakeEngine()
  const core = load({ engine: engine, adapter: adapter.getAdapter("match3") })
  core.start(1)
  const vm = core.swap("0,0", "0,1")
  assert.deepEqual(engine.calls.filter(function (c) { return c[0] === "swap" }), [["swap", "0,0", "0,1"]])
  assert.equal(vm.moves, 24)
  assert.equal(vm.score, 0)
  assert.equal(vm.status, "playing")
})

test("有匹配时算分并下落，目标达成后置 won 且判胜用 adapter.isWin", function () {
  const engine = fakeEngine({
    matches: [{ cells: ["0,0", "0,1", "0,2"], direction: "h" }],
    winOnSwap: true
  })
  // 下落一次后不再给匹配，避免连锁重复计分（本例只验单次 3 连）
  engine.dropGems = function () { engine.calls.push(["drop"]); engine.findMatches = function () { return [] } }
  const core = load({ engine: engine, adapter: adapter.getAdapter("match3") })
  core.start(1)
  const vm = core.swap("0,0", "0,1")
  assert.equal(vm.score, 30, "3 格 × 10 分")
  assert.ok(engine.calls.some(function (c) { return c[0] === "drop" }), "应触发下落")
  assert.equal(vm.status, "won")
  assert.equal(vm.won, true)
  assert.equal(vm.over, true)
})

test("步数用尽且目标未达成时判 lost（isOver 真、isWin 假）", function () {
  const engine = fakeEngine()
  const core = load({ engine: engine, adapter: adapter.getAdapter("match3") })
  core.start(1)
  core.state.game.moves = 1
  const vm = core.swap("0,0", "0,1")
  assert.equal(vm.moves, 0)
  assert.equal(vm.status, "lost")
  assert.equal(vm.over, true)
  assert.equal(vm.won, false)
})

test("非法交换不改动棋盘、不扣步数", function () {
  const engine = fakeEngine({ invalidSwap: true })
  const core = load({ engine: engine, adapter: adapter.getAdapter("match3") })
  core.start(1)
  const vm = core.swap("0,0", "0,1")
  assert.equal(vm.moves, 25)
  assert.equal(vm.status, "playing")
  assert.equal(engine.calls.filter(function (c) { return c[0] === "swap" }).length, 0)
})

test("view() 每次返回全新对象，外部改 cells 不污染内部", function () {
  const core = load({ engine: fakeEngine(), adapter: adapter.getAdapter("match3") })
  core.start(1)
  const vm = core.view()
  assert.notStrictEqual(vm, core.view())
  assert.notEqual(core.view().cells[0].gem, 999)
})

test("真实引擎冒烟：章节/关卡配置可从真实模块取到", function () {
  const core = load({ engine: match3, adapter: adapter.getAdapter("match3") })
  const vm = core.start(1)
  assert.equal(vm.cells.length, 81)
  assert.equal(vm.chapterName, "魔法森林")
  assert.equal(vm.levelTypeName, "普通关", "view 应暴露引擎 LEVEL_TYPE_INFO 的关卡类型名")
})

/** 造一个无三连的固定棋盘（(r+c)%6 行/列都递增），再摆出确定的交换局面 */
function fixedBoard (board) {
  for (let r = 0; r < 9; r++) {
    for (let c = 0; c < 9; c++) {
      board[r][c] = match3.createGemCell((r + c) % 6)
    }
  }
  // 第 0 行 [1,1,2,1]：交换 (0,2)↔(0,3) 后成三连 [1,1,1,2]
  ;[[0, 0, 1], [0, 1, 1], [0, 2, 2], [0, 3, 1]].forEach(function (x) {
    board[x[0]][x[1]].gem = x[2]
  })
}

test("真实引擎通关：swap 同步 goals 后 score/元素目标达成即 won", function () {
  const core = load({ engine: match3, adapter: adapter.getAdapter("match3") })
  core.start(1)
  const g = core.state.game
  fixedBoard(g.board)
  g.board[0][0].element = "coin" // 被消除时计入 collected.coin
  g.snails = []
  g.moves = 10
  g.goals = [
    { type: "score", target: 1, current: 0 },
    { type: "coin", target: 1, current: 0 }
  ]
  const vm = core.swap("0,2", "0,3")
  assert.ok(vm.score > 0, "三连应计分")
  assert.equal(vm.goals[0].current, vm.score, "score 类目标应同步为当前分数")
  assert.equal(vm.goals[1].current, 1, "元素类目标应同步为 collected[type]")
  assert.equal(vm.won, true, "真实引擎 checkGoalsComplete 应判通关")
  assert.equal(vm.status, "won")
})

test("连锁：按真实计分公式累加 combo 加成，且循环最多 64 次", function () {
  let calls = 0
  const engine = fakeEngine()
  engine.calculateScore = match3.calculateScore // 真实公式：combo>1 有 0.5×combo 加成
  engine.findMatches = function () { calls++; return calls <= 2 ? [{ cells: ["0,0", "0,1", "0,2"], direction: "h" }] : [] }
  const core = load({ engine: engine, adapter: adapter.getAdapter("match3") })
  core.start(1)
  const vm = core.swap("0,0", "0,1")
  assert.equal(calls, 3, "两轮匹配 + 一次终止探测")
  assert.equal(engine.calls.filter(function (c) { return c[0] === "drop" }).length, 2)
  // 第 1 轮 3×10×1=30；第 2 轮 3×10×(1+2×0.5)=60
  assert.equal(vm.score, 90, "应计入第二轮连锁加成")

  let forever = 0
  const stuck = fakeEngine()
  stuck.calculateScore = match3.calculateScore
  stuck.findMatches = function () { forever++; return [{ cells: ["0,0", "0,1", "0,2"], direction: "h" }] }
  const core2 = load({ engine: stuck, adapter: adapter.getAdapter("match3") })
  core2.start(1)
  core2.swap("0,0", "0,1")
  assert.equal(forever, 65, "guard 上限 64 轮 + 末尾一次探测，不会死循环")
})
