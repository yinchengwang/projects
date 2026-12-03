"use strict"
/** study/supply 功能类：core 测试（status + review 写回） */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

const STATUS = {
  tracks: [
    { track: "database", total: 3, todo: 1, draft: 1, verified: 1, rejected: 0 },
    { track: "algorithm", total: 2, todo: 0, draft: 0, verified: 2, rejected: 0 },
  ],
  gaps: [{ id: "db:x", title: "X", track: "database", missing: ["asserts", "statement"] }],
  reviewable: [{ id: "db:v", title: "V" }],
  warnings: ["提醒一句"],
}

test("load 整理各轨总数与缺口计数", async function () {
  const calls = []
  const core = harness.loadCore("shared/features/study/supply").create({
    api: { getJson: function (p) { calls.push(p); return Promise.resolve(STATUS) } },
  })
  const vm = await core.load()
  assert.equal(calls[0], "/study/api/supply/status")
  assert.deepEqual(vm.totals, { todo: 1, draft: 1, verified: 3, rejected: 0 })
  assert.deepEqual(vm.gapCounts, { asserts: 1, statement: 1 })
  assert.equal(vm.reviewable.length, 1)
  assert.deepEqual(vm.warnings, ["提醒一句"])
})

test("review 走 POST 真实端点，通过/打回写回 state", async function () {
  const calls = []
  const core = harness.loadCore("shared/features/study/supply").create({
    api: {
      getJson: function () { return Promise.resolve(STATUS) },
      postJson: function (p, b) { calls.push({ path: p, body: b }); return Promise.resolve({ ok: true }) },
    },
  })
  await core.load()
  const vm = await core.review("db:v", true)
  assert.deepEqual(calls[0], { path: "/study/api/supply/review/db%3Av", body: { passed: true, note: "" } })
  assert.equal(vm.reviews["db:v"].passed, true)
  assert.ok(vm.notice.indexOf("已写回") !== -1)
  const bad = await core.review("db:v", false)
  assert.equal(bad.reviews["db:v"].passed, false)
})

test("缺 api 报错；失败写 error 与中文提示", async function () {
  const m = harness.loadCore("shared/features/study/supply")
  assert.throws(function () { m.create({}) }, /需要注入 api/)
  const core = m.create({ api: { getJson: function () { return Promise.reject(new Error("断网")) } } })
  const vm = await core.load()
  assert.equal(vm.error, "断网")
})

test("view() 返回浅拷贝：改 vm 里的 tracks/gaps/warnings 不污染内部状态", async function () {
  const core = harness.loadCore("shared/features/study/supply").create({
    api: { getJson: function () { return Promise.resolve(STATUS) } },
  })
  const vm = await core.load()
  vm.tracks[0].total = 999
  vm.gaps[0].title = "外部改的"
  vm.warnings.push("外部加的")
  const again = core.view()
  assert.equal(again.tracks[0].total, 3)
  assert.equal(again.gaps[0].title, "X")
  assert.deepEqual(again.warnings, ["提醒一句"])
})
