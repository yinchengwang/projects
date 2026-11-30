"use strict"
/**
 * games-scoring.test.js —— 统一计分函数
 */

const test = require("node:test")
const assert = require("node:assert")

const { computeScore, clampScore } = require("../../shared/games/scoring.js")

test("基础分乘难度系数", function () {
  assert.strictEqual(computeScore({ base: 100, level: 2 }), 200)
  assert.strictEqual(computeScore({ base: 100 }), 100)
})

test("用时超过封顶的部分每秒扣 1 分", function () {
  // 封顶 10 秒，实际用了 15 秒 → 超 5 秒 → 扣 5 分
  assert.strictEqual(
    computeScore({ base: 100, durationMs: 15000, timeCap: 10000 }),
    95
  )
})

test("用时没超封顶不扣分", function () {
  assert.strictEqual(
    computeScore({ base: 100, durationMs: 5000, timeCap: 10000 }),
    100
  )
})

test("没有 timeCap 就不按用时扣分", function () {
  assert.strictEqual(computeScore({ base: 100, durationMs: 999999 }), 100)
})

test("提示次数按 penaltyPerHint 扣分", function () {
  // 扣分确实生效：基础分 300，扣 3 × 50 = 150
  assert.strictEqual(
    computeScore({ base: 300, hints: 3, penaltyPerHint: 50 }),
    150
  )
  // 扣到负数时由最终分下限兜住（原始分 100 − 3 × 50 = −50 → 0）
  assert.strictEqual(
    computeScore({ base: 100, hints: 3, penaltyPerHint: 50 }),
    0
  )
})

test("最终分最低 0，不会是负数", function () {
  assert.strictEqual(computeScore({ base: 10, hints: 10, penaltyPerHint: 50 }), 0)
})

test("小数基础分会取整", function () {
  assert.strictEqual(computeScore({ base: 100.7 }), 101)
})

test("clampScore 把负数夹到 0", function () {
  assert.strictEqual(clampScore(-5), 0)
  assert.strictEqual(clampScore(5.6), 6)
  assert.strictEqual(clampScore(0), 0)
})
