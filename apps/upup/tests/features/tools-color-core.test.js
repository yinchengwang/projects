"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("toRgb 模式把 HEX 转成 rgb 文本", function () {
  const core = harness.loadCore("shared/features/tools/color").create()
  const r = core.run("#0284C7", "toRgb")
  assert.equal(r.ok, true)
  assert.equal(r.output, "rgb(2, 132, 199)")
  assert.equal(r.error, "")
})

test("toHex 模式把 rgb(...) 转成 HEX", function () {
  const core = harness.loadCore("shared/features/tools/color").create()
  const r = core.run("rgb(2, 132, 199)", "toHex")
  assert.equal(r.ok, true)
  assert.equal(r.output.toLowerCase(), "#0284c7")
})

test("非法 HEX 输入返回错误", function () {
  const core = harness.loadCore("shared/features/tools/color").create()
  const r = core.run("#zzz", "toRgb")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})

test("未知 mode 返回错误", function () {
  const core = harness.loadCore("shared/features/tools/color").create()
  const r = core.run("#fff", "nope")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
})
