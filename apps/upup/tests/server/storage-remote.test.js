"use strict"
/**
 * storage 远端代理单元测试：window.UPUP_REMOTE_STORAGE 存在时
 * exportAll / usage 必须读远端数据。
 */
const test = require("node:test")
const assert = require("node:assert/strict")

function withWindow (fn) {
  const previous = global.window
  const storage = {
    data: Object.create(null),
    get (k, d) { return k in this.data ? this.data[k] : d },
    set (k, v) { this.data[k] = v },
    remove (k) { delete this.data[k] },
    keys () { return Object.keys(this.data) },
    clearAll () { this.data = Object.create(null) }
  }
  global.window = { UPUP_REMOTE_STORAGE: storage }
  try { return fn(storage) } finally {
    if (previous === undefined) delete global.window
    else global.window = previous
  }
}

test("远端模式下 exportAll 导出远端镜像数据", () => {
  const storage = require("../../shared/core/storage.js")
  withWindow(function () {
    const remote = global.window.UPUP_REMOTE_STORAGE
    remote.set("todos", [{ id: 1, text: "远端待办" }])
    const parsed = JSON.parse(storage.exportAll())
    assert.deepEqual(parsed.data.todos, [{ id: 1, text: "远端待办" }])
    assert.ok(parsed.exportedAt)
  })
})

test("远端模式下 usage 统计远端数据键与容量", () => {
  const storage = require("../../shared/core/storage.js")
  withWindow(function () {
    const remote = global.window.UPUP_REMOTE_STORAGE
    remote.set("mood", "x".repeat(2048))
    const stat = storage.usage()
    assert.equal(stat.keys, 1)
    assert.ok(stat.currentSize >= 2, "2KB 数据应统计为至少 2KB，实际 " + stat.currentSize)
  })
})

test("无远端对象时 exportAll/usage 不报错（Node 环境）", () => {
  const storage = require("../../shared/core/storage.js")
  const parsed = JSON.parse(storage.exportAll())
  assert.ok(parsed && parsed.data)
})
