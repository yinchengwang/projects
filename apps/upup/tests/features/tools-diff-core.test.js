"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("diff 文本包含新增与删除标记", function () {
  const core = harness.loadCore("shared/features/tools/diff").create()
  const r = core.run("abc", "abd")
  assert.equal(r.ok, true)
  assert.match(r.output, /\+ d/)
  assert.match(r.output, /- c/)
  assert.equal(r.error, "")
})

test("两侧相同则无增删行", function () {
  const core = harness.loadCore("shared/features/tools/diff").create()
  const r = core.run("abc", "abc")
  assert.equal(r.ok, true)
  assert.equal(r.output, "  abc")
})

test("空输入返回空结果而不是抛异常", function () {
  const core = harness.loadCore("shared/features/tools/diff").create()
  const r = core.run("", "")
  assert.equal(r.ok, true)
  assert.equal(r.output, "")
})
