"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const snake = require("../../shared/games/snake.js")
const adapter = require("../../shared/games/engine-adapter.js")

function load (opts) { return harness.loadCore("shared/features/games/snake").create(opts) }

/** 可控引擎桩：按真实 snake 引擎的字段与签名造状态 */
function fakeEngine (cfg) {
  const c = cfg || {}
  return {
    Direction: snake.Direction,
    dirs: [],
    ticks: 0,
    createInitialState: function () {
      return {
        snake: [{ x: 3, y: 2 }, { x: 4, y: 2 }, { x: 5, y: 2 }],
        food: { x: 5, y: 3 },
        direction: snake.Direction.RIGHT,
        nextDirection: snake.Direction.RIGHT,
        score: 0,
        isGameOver: false,
        speed: 150
      }
    },
    setDirection: function (state, dir) {
      this.dirs.push(dir)
      state.nextDirection = dir
    },
    tick: function (state) {
      this.ticks++
      if (c.scoreOnTick) state.score += c.scoreOnTick
      if (c.overOnTick) state.isGameOver = true
    },
    getGrid: function (state) {
      const grid = []
      for (let r = 0; r < 15; r++) {
        const row = []
        for (let col = 0; col < 20; col++) row.push(0)
        grid.push(row)
      }
      grid[2][5] = 3
      return grid
    }
  }
}

test("create() 初始状态 ready；缺 engine/adapter 抛中文错误", function () {
  const core = load({ engine: snake, adapter: adapter.getAdapter("snake") })
  assert.equal(core.view().status, "ready")
  assert.throws(function () { load({ adapter: adapter.getAdapter("snake") }) }, /snake 核心需要注入 engine 与 adapter/)
  assert.throws(function () { load({ engine: snake }) }, /snake 核心需要注入 engine 与 adapter/)
})

test("start() 后进入 playing，grid 来自真实引擎且每次返回新对象", function () {
  const engine = fakeEngine()
  const core = load({ engine: engine, adapter: adapter.getAdapter("snake"), bestScore: 55 })
  const vm = core.start()
  assert.equal(vm.status, "playing")
  assert.equal(vm.best, 55)
  assert.equal(vm.cols, 20)
  assert.equal(vm.rows, 15)
  assert.deepEqual(vm.grid[2][5], 3)
  vm.grid[2][5] = 999
  assert.equal(core.view().grid[2][5], 3, "外部改 grid 不应污染内部")
  assert.notStrictEqual(core.view(), core.view())
})

test("move('up') 按真实 Direction 设置方向并推进一帧", function () {
  const engine = fakeEngine({ scoreOnTick: 10 })
  const core = load({ engine: engine, adapter: adapter.getAdapter("snake") })
  core.start()
  const vm = core.move("up", core.state.startedAt)
  assert.deepEqual(engine.dirs, [snake.Direction.UP], "应传真实引擎的方向枚举值")
  assert.equal(engine.ticks, 1)
  assert.equal(vm.score, 10)
})

test("move() 撞墙后 status=over 且 isWin=false", function () {
  const engine = fakeEngine({ overOnTick: true, scoreOnTick: 30 })
  const core = load({ engine: engine, adapter: adapter.getAdapter("snake") })
  core.start()
  const vm = core.move("left", core.state.startedAt)
  assert.equal(vm.status, "over")
  assert.equal(vm.over, true)
  assert.equal(vm.won, false, "贪吃蛇没有胜利条件")
  const before = engine.ticks
  core.move("left", core.state.startedAt)
  assert.equal(engine.ticks, before, "结束后不应再推进")
})

test("时间惩罚：超出部分每秒扣 1 分且不为负", function () {
  const core = load({
    engine: fakeEngine({ scoreOnTick: 10 }),
    adapter: adapter.getAdapter("snake"),
    timeCap: 1000
  })
  core.start()
  const vm = core.move("up", core.state.startedAt + 3000)
  assert.equal(vm.score, 8, "超出 2 秒扣 2 分")
})

test("真实引擎冒烟：createInitialState 字段可被 core 直接映射", function () {
  const core = load({ engine: snake, adapter: adapter.getAdapter("snake") })
  const vm = core.start()
  assert.equal(vm.grid.length, snake.SNAKE_CONFIG.GRID_HEIGHT)
  assert.equal(vm.grid[0].length, snake.SNAKE_CONFIG.GRID_WIDTH)
  assert.equal(vm.score, 0)
  assert.equal(vm.over, false)
})
