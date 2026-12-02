"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("合法 JSON 被格式化（2 空格缩进）", function () {
  const core = harness.loadCore("shared/features/tools/json-format").create()
  const r = core.run('{"a":1,"b":[2,3]}')
  assert.equal(r.ok, true)
  assert.ok(r.output.indexOf('\n') >= 0, "应多行")
  assert.ok(r.output.indexOf('  "a"') >= 0, "应 2 空格缩进")
})

test("非法 JSON 返回错误提示且 output 为空", function () {
  const core = harness.loadCore("shared/features/tools/json-format").create()
  const r = core.run("{bad}")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})

test("空输入返回错误而不是抛异常", function () {
  const core = harness.loadCore("shared/features/tools/json-format").create()
  const r = core.run("")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})
