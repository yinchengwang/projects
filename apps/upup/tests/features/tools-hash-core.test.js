"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("djb2 算法返回 8 位十六进制", function () {
  const core = harness.loadCore("shared/features/tools/hash").create()
  const r = core.run("hello", "djb2")
  assert.equal(r.ok, true)
  assert.match(r.output, /^[0-9a-f]{8}$/)
  assert.equal(r.error, "")
})

test("crc32 算法返回标准校验值", function () {
  const core = harness.loadCore("shared/features/tools/hash").create()
  const r = core.run("123456789", "crc32")
  assert.equal(r.ok, true)
  assert.equal(r.output, "cbf43926")
})

test("未知 algo 返回错误", function () {
  const core = harness.loadCore("shared/features/tools/hash").create()
  const r = core.run("abc", "md5")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})
