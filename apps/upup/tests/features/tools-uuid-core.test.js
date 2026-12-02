"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("run() 返回一个符合 v4 格式的 UUID", function () {
  const core = harness.loadCore("shared/features/tools/uuid").create()
  const r = core.run()
  assert.equal(r.ok, true)
  assert.match(r.output, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
  assert.equal(r.error, "")
})

test("连续调用返回不同值，且格式始终合法", function () {
  const core = harness.loadCore("shared/features/tools/uuid").create()
  const a = core.run()
  const b = core.run()
  assert.notEqual(a.output, b.output)
  assert.equal(b.ok, true)
  assert.match(b.output, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
})
