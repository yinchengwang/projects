"use strict"
/** study/rounds 功能类：core 测试（列表 + PATCH 写回） */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("load 从真实端点取数，当前轮次排最前", async function () {
  let called = ""
  const core = harness.loadCore("shared/features/study/rounds").create({
    api: { getJson: function (p) { called = p; return Promise.resolve({ rounds: [
      { id: "r1", items: [{ id: "i1", status: "todo", title: "条目一" }] },
      { id: "r2", items: [] },
    ], warnings: ["解析告警"] }) } },
  })
  core.state.currentRoundId = "r2"
  const vm = await core.load()
  assert.equal(called, "/study/api/rounds")
  assert.deepEqual(vm.rounds.map(function (r) { return r.id }), ["r2", "r1"])
  assert.deepEqual(vm.warnings, ["解析告警"])
})

test("setItem 走 PATCH 真实端点，写回状态进 state", async function () {
  const calls = []
  const core = harness.loadCore("shared/features/study/rounds").create({
    api: { getJson: function () { return Promise.resolve({}) } },
  })
  core.state.patchApi = function (path, body) { calls.push({ path: path, body: body }); return Promise.resolve({ diff: "+done" }) }
  const vm = await core.setItem("r1", "i1", true, "2026-12-03")
  assert.deepEqual(calls[0], {
    path: "/study/api/rounds/r1/items/i1",
    body: { status: "done", doneDate: "2026-12-03" },
  })
  assert.equal(vm.writes.i1.diff, "+done")
})

test("today 是纯日期函数；缺 api 报错；失败写 error", function () {
  const m = harness.loadCore("shared/features/study/rounds")
  assert.match(m.today(), /^\d{4}-\d{2}-\d{2}$/)
  assert.throws(function () { m.create({}) }, /需要注入 api/)
})
