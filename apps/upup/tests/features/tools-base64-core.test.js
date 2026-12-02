"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("encode 模式编码中文为 base64", function () {
  const core = harness.loadCore("shared/features/tools/base64").create()
  const r = core.run("中文", "encode")
  assert.equal(r.ok, true)
  assert.equal(r.output, "5Lit5paH")
  assert.equal(r.error, "")
})

test("decode 模式还原编码结果", function () {
  const core = harness.loadCore("shared/features/tools/base64").create()
  const r = core.run("5Lit5paH", "decode")
  assert.equal(r.ok, true)
  assert.equal(r.output, "中文")
})

test("未知 mode 返回错误", function () {
  const core = harness.loadCore("shared/features/tools/base64").create()
  const r = core.run("abc", "nope")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})
