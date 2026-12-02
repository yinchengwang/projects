"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("匹配结果统计命中次数", function () {
  const core = harness.loadCore("shared/features/tools/regex-test").create()
  const r = core.run("\\d+", "g", "a1b22c333")
  assert.equal(r.ok, true)
  assert.match(r.output, /命中 3 处/)
  assert.equal(r.error, "")
})

test("关闭 g 修饰符只命中一次", function () {
  const core = harness.loadCore("shared/features/tools/regex-test").create()
  const r = core.run("\\d+", "", "a1b22")
  assert.equal(r.ok, true)
  assert.match(r.output, /命中 1 处/)
})

test("无命中时输出无命中", function () {
  const core = harness.loadCore("shared/features/tools/regex-test").create()
  const r = core.run("z", "g", "abc")
  assert.equal(r.ok, true)
  assert.match(r.output, /无命中/)
})

test("非法正则返回错误", function () {
  const core = harness.loadCore("shared/features/tools/regex-test").create()
  const r = core.run("[", "g", "abc")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
})
