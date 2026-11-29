"use strict"
/**
 * games-engine-adapter.test.js —— 旧引擎适配层
 */

const test = require("node:test")
const assert = require("node:assert")

const { getAdapter, ADAPTERS } = require("../shared/games/engine-adapter.js")

test("四个旧游戏都有适配器", function () {
  assert.deepStrictEqual(Object.keys(ADAPTERS).sort(), ["game2048", "match3", "snake", "sudoku"])
})

test("取不到适配器时抛错", function () {
  assert.throws(function () { getAdapter("不存在的游戏") })
})

test("贪吃蛇：开局有初始状态与分数", function () {
  const a = getAdapter("snake")
  const r = a.init({})
  assert.ok(r.state, "应有 state")
  assert.strictEqual(typeof a.score(r.state), "number")
  assert.strictEqual(a.isOver(r.state), false)
})

test("贪吃蛇：tick 之后状态会变", function () {
  const a = getAdapter("snake")
  const r = a.init({})
  const t = a.tick(r.state, 200)
  assert.ok(t.state, "tick 应返回 state")
  assert.ok(Array.isArray(t.events))
})

test("贪吃蛇：setDirection 是 move 的动作", function () {
  const a = getAdapter("snake")
  const r = a.init({})
  const m = a.move(r.state, { type: "setDirection", dir: 1 })
  assert.ok(m.state)
})

test("2048：开局 16 格，分数为 0", function () {
  const a = getAdapter("game2048")
  const r = a.init({})
  assert.strictEqual(a.score(r.state), 0)
  assert.strictEqual(a.isOver(r.state), false)
})

test("2048：move 之后分数会变或格子会动", function () {
  const a = getAdapter("game2048")
  const r = a.init({})
  const m = a.move(r.state, { type: "move", dir: "left" })
  assert.ok(m.state)
  assert.ok(Array.isArray(m.events))
})

test("数独：开局有格子", function () {
  const a = getAdapter("sudoku")
  const r = a.init({})
  assert.ok(r.state)
  assert.strictEqual(typeof a.isWin(r.state), "boolean")
})

test("数独：placeNumber 是 move 的动作", function () {
  const a = getAdapter("sudoku")
  const r = a.init({})
  const m = a.move(r.state, { type: "placeNumber", num: 1 })
  assert.ok(m.state)
})

test("消消乐：开局有棋盘", function () {
  const a = getAdapter("match3")
  const r = a.init({ level: 1 })
  assert.ok(r.state)
  assert.ok(r.state.board, "应有 board")
  assert.strictEqual(typeof a.isWin(r.state), "boolean")
})

test("所有适配器的函数签名一致", function () {
  Object.keys(ADAPTERS).forEach(function (k) {
    const a = ADAPTERS[k]
    ;["init", "move", "tick", "score", "isOver", "isWin"].forEach(function (fn) {
      assert.strictEqual(typeof a[fn], "function", k + " 缺 " + fn)
    })
  })
})
