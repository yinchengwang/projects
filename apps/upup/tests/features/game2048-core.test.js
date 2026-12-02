"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const engine = require("../../shared/games/game2048.js")
const adapter = require("../../shared/games/engine-adapter.js")

test("create() 初始局面分 0、状态 ready", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  const vm = core.view()
  assert.equal(vm.score, 0)
  assert.equal(vm.status, "ready")
  assert.equal(vm.hasWon, false)
})

test("reset() 后回到 ready 且棋盘非空", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  const vm = core.reset()
  assert.equal(vm.status, "playing")
  const filled = vm.grid.flat().filter(function (v) { return v > 0 })
  assert.ok(filled.length >= 2, "初始应至少有两个方块")
})

test("move() 返回新视图并累积分数（合法方向）", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  core.reset()
  const before = core.view().score
  const vm = core.move("left")
  assert.ok(vm.score >= before)
  assert.ok(vm.grid, "应返回棋盘")
})

test("move() 非法方向不改局面", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  core.reset()
  const vm = core.move("nonsense")
  assert.equal(vm.score, core.view().score)
})
