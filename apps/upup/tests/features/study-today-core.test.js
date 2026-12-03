"use strict"
/** study/today 功能类：core 测试 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function fakeApi (p) {
  return {
    getJson: function (path) { return Promise.resolve((p || {})[path] || {}) },
    postJson: function () { return Promise.resolve({}) },
  }
}

test("load 从真实三端点取数并派生进度", async function () {
  const core = harness.loadCore("shared/features/study/today").create({
    api: fakeApi({
      "/study/api/next": { action: { kind: "review", problemId: "lc1", title: "题一", estimatedMinutes: 5 }, reviewQueueLength: 3 },
      "/study/api/progress": { solved: 2, reviewed: 1, reviewMinutes: 6, quota: { questions: 3, limitQuestions: 10 } },
      "/study/api/health": { node: "v1", attempts: 7, learning: { ok: true, root: "learning" }, bank: { problemCount: 42 } },
    }),
  })
  const vm = await core.load()
  assert.equal(vm.actionLabel, "到期复习")
  assert.equal(vm.reviewQueueLength, 3)
  assert.equal(vm.quotaPercent, 30)
  assert.equal(vm.learningOk, true)
  assert.equal(vm.bank.problemCount, 42)
})

test("core 不依赖 DOM；失败写 error；缺 api 报错", async function () {
  const create = harness.loadCore("shared/features/study/today").create
  assert.throws(function () { create({}) }, /需要注入 api/)
  const broken = create({
    api: { getJson: function () { return Promise.reject(new Error("服务不可用")) } },
  })
  const vm = await broken.load()
  assert.equal(vm.error, "服务不可用")
  assert.deepEqual(harness.loadCore("shared/features/study/today").quotaPercent({ quota: { questions: 20, limitQuestions: 10 } }), 100)
})
