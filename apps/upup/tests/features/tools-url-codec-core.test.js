"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("encode 模式编码特殊字符", function () {
  const core = harness.loadCore("shared/features/tools/url-codec").create()
  const r = core.run("a=1&b=中", "encode")
  assert.equal(r.ok, true)
  assert.ok(r.output.indexOf("%26") >= 0)
  assert.equal(r.error, "")
})

test("decode 模式还原编码结果", function () {
  const core = harness.loadCore("shared/features/tools/url-codec").create()
  const src = "key=值 with space&x=1"
  const enc = core.run(src, "encode").output
  const r = core.run(enc, "decode")
  assert.equal(r.ok, true)
  assert.equal(r.output, src)
})

test("未知 mode 返回错误", function () {
  const core = harness.loadCore("shared/features/tools/url-codec").create()
  const r = core.run("abc", "nope")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})
