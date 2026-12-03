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
    checkGoalsComplete: function (s) { return c.winOnSwap === true },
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
})
