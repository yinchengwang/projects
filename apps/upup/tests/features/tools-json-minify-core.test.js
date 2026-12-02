"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("合法 JSON 被压缩（无多余空格）", function () {
  const core = harness.loadCore("shared/features/tools/json-minify").create()
  const r = core.run('{ "a" : 1, "b" : [ 2, 3 ] }')
  assert.equal(r.ok, true)
  assert.equal(r.output, '{"a":1,"b":[2,3]}')
  assert.equal(r.error, "")
})

test("非法 JSON 返回错误提示且不抛异常", function () {
  const core = harness.loadCore("shared/features/tools/json-minify").create()
  const r = core.run("{bad}")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})

test("空输入返回错误", function () {
  const core = harness.loadCore("shared/features/tools/json-minify").create()
  const r = core.run("  ")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
})
