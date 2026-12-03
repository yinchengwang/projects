"use strict"
/** study/review 功能类：core 测试（next + grade，SM-2 四档） */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("四档 quality 固定为 1/2/3/5，load 用真实端点", async function () {
  const m = harness.loadCore("shared/features/study/review")
  assert.deepEqual(m.BUTTONS.map(function (b) { return b.quality }), [1, 2, 3, 5])
  const calls = []
  const core = m.create({
    api: {
      getJson: function (p) { calls.push(p); return Promise.resolve({ action: { kind: "review", problemId: "lc1", title: "题一" }, reviewQueueLength: 2 }) },
      postJson: function (p, b) { calls.push({ path: p, body: b }); return Promise.resolve({ nextReviewAt: "2026-12-10", intervalDays: 7 }) },
    },
  })
  const vm = await core.load()
  assert.equal(calls[0], "/study/api/next")
  assert.equal(vm.reviewable, true)
  await core.grade(5)
  assert.deepEqual(calls[1], { path: "/study/api/review/lc1/grade", body: { quality: 5 } })
  assert.equal(core.view().grade.intervalDays, 7)
})

test("非法档位不请求；缺 api 报错；失败写 error", async function () {
  const m = harness.loadCore("shared/features/study/review")
  assert.throws(function () { m.create({}) }, /需要注入 api/)
  let called = false
  const core = m.create({
    api: {
      getJson: function () { return Promise.resolve({}) },
      postJson: function () { called = true; return Promise.resolve({}) },
    },
  })
  await core.load()
  await core.grade(0)
  assert.equal(called, false)
  const broken = m.create({
    api: { getJson: function () { return Promise.reject(new Error("断网")) } },
  })
  assert.equal((await broken.load()).error, "断网")
})
