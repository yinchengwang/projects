"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("毫秒时间戳输出可读日期与秒级时间戳", function () {
  const core = harness.loadCore("shared/features/tools/timestamp").create()
  const r = core.run("1700000000000")
  assert.equal(r.ok, true)
  assert.ok(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/.test(r.output), "应包含可读日期")
  assert.ok(r.output.indexOf("1700000000") >= 0, "应包含秒级时间戳")
  assert.equal(r.error, "")
})

test("秒级时间戳自动识别并换算为毫秒", function () {
  const core = harness.loadCore("shared/features/tools/timestamp").create()
  const r = core.run("1700000000")
  assert.equal(r.ok, true)
  assert.ok(r.output.indexOf("1700000000000") >= 0)
})

test("日期字符串可被识别", function () {
  const core = harness.loadCore("shared/features/tools/timestamp").create()
  const r = core.run("2026-10-22 09:00:00")
  assert.equal(r.ok, true)
  assert.ok(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/.test(r.output))
})

test("非法输入返回错误", function () {
  const core = harness.loadCore("shared/features/tools/timestamp").create()
  const r = core.run("not-a-date")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})

test("空输入返回错误", function () {
  const core = harness.loadCore("shared/features/tools/timestamp").create()
  const r = core.run("  ")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
})
