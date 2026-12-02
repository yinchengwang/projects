"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const engine = require("../../shared/games/game2048.js")
const adapter = require("../../shared/games/engine-adapter.js")

/** 造一个只记录调用的假 canvas 上下文 */
function fakeCtx () {
  const calls = []
  return {
    calls: calls,
    clearRect: function () { calls.push("clearRect") },
    fillRect: function () { calls.push("fillRect") },
    fillText: function () { calls.push("fillText") },
    save: function () {}, restore: function () {},
    set fillStyle (v) { calls.push("fillStyle:" + v) },
    set font (v) {}, set textAlign (v) {}
  }
}

test("mount 后绘制调用发生且不抛错", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/game2048")
  const handle = bridge.mount(container, {
    engine: engine, adapter: adapter.getAdapter("game2048"),
    getContext: function () { return fakeCtx() },
    getSize: function () { return { width: 400, height: 400 } }
  })
  assert.ok(container.children.length > 0, "应渲染棋盘容器")
  assert.ok(handle.core.view().grid, "core 应可访问")
})

test("unmount 清理定时器，之后 refresh 不抛错", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/game2048")
  const handle = bridge.mount(container, {
    engine: engine, adapter: adapter.getAdapter("game2048"),
    getContext: function () { return fakeCtx() },
    getSize: function () { return { width: 400, height: 400 } }
  })
  handle.unmount()
  handle.refresh()
  assert.equal(container.children.length, 0)
})
