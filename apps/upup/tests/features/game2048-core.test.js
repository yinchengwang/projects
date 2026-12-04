"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const engine = require("../../shared/games/game2048.js")
const adapter = require("../../shared/games/engine-adapter.js")

/**
 * 可控引擎桩：固定棋盘与分数，move 按配置原地改 state。
 * 测试用它替代真实随机引擎，保证每条断言确定。
 */
function fakeEngine (cfg) {
  const c = cfg || {}
  const fake = {
    created: [],
    dirs: [],
    kept: 0,
    createInitialState: function (bestScore) {
      const state = {
        board: [[2, 0, 0, 0], [0, 4, 0, 0], [0, 0, 8, 0], [0, 0, 0, 16]],
        score: 0,
        bestScore: Number(bestScore) || 0,
        hasWon: false,
        isGameOver: false,
        keepGoing: false
      }
      fake.created.push(bestScore)
      if (c.onInit) c.onInit(state)
      return state
    },
    move: function (state, dir) {
      fake.dirs.push(dir)
      if (c.moved === false) return { moved: false, mergedTile: 0 }
      state.score += c.addScore || 0
      if (c.winOnMove) state.hasWon = true
      if (c.overOnMove) state.isGameOver = true
      return { moved: true, mergedTile: c.mergedTile || 0 }
    },
    keepGoing: function (state) {
      fake.kept += 1
      state.keepGoing = true
    }
  }
  return fake
}

/** 可控适配器桩：严格按 state 字段判定胜负 */
function fakeAdapter () {
  return {
    isWin: function (state) { return !!state.hasWon },
    isOver: function (state) { return !!state.isGameOver }
  }
}

function loadCore (opts) {
  return harness.loadCore("shared/features/games/game2048").create(opts)
}

function makeCore (cfg, opts) {
  const options = opts || {}
  return loadCore(Object.assign({
    engine: cfg.engine || fakeEngine(),
    adapter: cfg.adapter || fakeAdapter()
  }, options))
}

test("create() 初始局面分 0、状态 ready", function () {
  const core = makeCore({ engine: engine, adapter: adapter.getAdapter("game2048") })
  const vm = core.view()
  assert.equal(vm.score, 0)
  assert.equal(vm.status, "ready")
  assert.equal(vm.hasWon, false)
})

test("reset() 后进入 playing 且棋盘非空", function () {
  const core = makeCore({ engine: engine, adapter: adapter.getAdapter("game2048") })
  const vm = core.reset()
  assert.equal(vm.status, "playing")
  const filled = vm.grid.flat().filter(function (v) { return v > 0 })
  assert.ok(filled.length >= 2, "初始应至少有两个方块")
})

test("move() 走合法方向并累加分数", function () {
  const fake = fakeEngine({ addScore: 8 })
  const core = makeCore({ engine: fake })
  core.reset()
  const vm = core.move("left")
  assert.equal(vm.score, 8)
  assert.deepEqual(fake.dirs, ["left"])
})

test("move() 非法方向不改局面", function () {
  const fake = fakeEngine({ moved: false, addScore: 8 })
  const core = makeCore({ engine: fake })
  core.reset()
  const before = core.view()
  const vm = core.move("nonsense")
  assert.equal(vm.score, before.score)
  assert.deepEqual(vm.grid, before.grid)
  assert.deepEqual(fake.dirs, ["nonsense"])
})

test("view() 映射 best/score/grid，且 grid 是拷贝", function () {
  const fake = fakeEngine({ onInit: function (state) { state.score = 12 } })
  const core = makeCore({ engine: fake }, { bestScore: 77 })
  const vm = core.view()
  assert.equal(vm.score, 12)
  assert.equal(vm.best, 77)
  assert.deepEqual(fake.created, [77], "bestScore 应透传给 createInitialState")
  assert.deepEqual(vm.grid, [[2, 0, 0, 0], [0, 4, 0, 0], [0, 0, 8, 0], [0, 0, 0, 16]])
  vm.grid[0][0] = 999
  assert.equal(core.view().grid[0][0], 2, "外部改 grid 不应污染内部棋盘")
})

test("时间惩罚：超出部分每秒扣 1 分且分数不为负", function () {
  const core = makeCore({}, { timeCap: 1000 })
  core.reset()
  const startedAt = core.state.startedAt
  const vm = core.move("left", startedAt + 3000)
  assert.equal(vm.score, 0, "得 0 分扣 2 分应夹到 0")

  const scored = makeCore({ engine: fakeEngine({ addScore: 10 }) }, { timeCap: 1000 })
  scored.reset()
  const vm2 = scored.move("left", scored.state.startedAt + 3000)
  assert.equal(vm2.score, 8, "超出 2 秒应扣 2 分")
})

test("胜利时机：合成那一步才 won，继续后 hasWon 收敛且仍可移动", function () {
  const fake = fakeEngine({ winOnMove: true, addScore: 4 })
  const core = makeCore({ engine: fake })
  core.reset()
  const won = core.move("left", core.state.startedAt)
  assert.equal(won.status, "won")
  assert.equal(won.hasWon, true)

  const resumed = core.continueAfterWin()
  assert.equal(resumed.hasWon, false)
  assert.equal(resumed.status, "playing")
  assert.equal(resumed.keepGoing, true)
  assert.equal(fake.kept, 1, "应调用引擎 keepGoing")

  const next = core.move("left", core.state.startedAt)
  assert.equal(next.score, 8, "继续后仍可移动并计分")
  assert.equal(next.status, "playing")
  assert.equal(next.hasWon, false)
})

test("结束状态：move 后 isGameOver 判为 over", function () {
  const core = makeCore({ engine: fakeEngine({ overOnMove: true, addScore: 2 }) })
  core.reset()
  const vm = core.move("left", core.state.startedAt)
  assert.equal(vm.status, "over")
})

test("未开始就 move：状态保持 ready 且棋盘不变", function () {
  const fake = fakeEngine()
  const core = makeCore({ engine: fake })
  const before = core.view()
  const vm = core.move("left")
  assert.equal(vm.status, "ready")
  assert.deepEqual(vm.grid, before.grid)
  assert.equal(fake.dirs.length, 0, "ready 状态不应调用引擎 move")
})

test("create() 缺 engine 或 adapter 时抛中文错误", function () {
  assert.throws(function () { loadCore({ adapter: fakeAdapter() }) },
    /game2048 核心需要注入 engine 与 adapter/)
  assert.throws(function () { loadCore({ engine: fakeEngine() }) },
    /game2048 核心需要注入 engine 与 adapter/)
})

test("view().mergedTile 反映本步合并出的最大方块值，与 legacy result.mergedTile 同口径", function () {
  // 成就层（shared/games/achievements.js:97-98）靠 tileValue 区分「合成 2048」与「合成 4096」，
  // 所以 core 必须把**本步**的合并值透出来；写死 2048 会让 4096 成就永不可达。
  const core = makeCore({ engine: fakeEngine({ mergedTile: 4096 }) })
  core.reset()
  assert.equal(core.view().mergedTile, 0, "reset 后尚未走步，应为 0")
  const vm = core.move("left")
  assert.equal(vm.mergedTile, 4096, "本步合并出 4096 时 view 应透出 4096")
})

test("view().mergedTile 每步归零，不残留上一步的值", function () {
  // 否则页面会拿旧值重复评估成就：这一步没合成任何方块，却仍报 4096。
  const plain = makeCore({ engine: fakeEngine({ mergedTile: 0 }) })
  plain.reset()
  plain.move("left")
  assert.equal(plain.view().mergedTile, 0, "普通一步没合成，应为 0")

  const second = makeCore({ engine: fakeEngine({ mergedTile: 4 }) })
  second.reset()
  second.move("left")
  assert.equal(second.view().mergedTile, 4, "引擎报 4 时应透出 4")
})

test("continueAfterWin() 后 mergedTile 归零", function () {
  const core = makeCore({ engine: fakeEngine({ mergedTile: 2048, winOnMove: true }) })
  core.reset()
  core.move("left")
  assert.equal(core.view().mergedTile, 2048)
  const vm = core.continueAfterWin()
  assert.equal(vm.mergedTile, 0, "继续游戏后不应残留上一步的合并值")
})
