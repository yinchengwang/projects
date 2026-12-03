"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

function fakeCtx () {
  const calls = []
  return {
    calls: calls,
    clearRect: function () { calls.push("clearRect") },
    fillRect: function () { calls.push("fillRect") },
    beginPath: function () { calls.push("beginPath") },
    fill: function () { calls.push("fill") },
    moveTo: function () {}, lineTo: function () {},
    quadraticCurveTo: function () {}, closePath: function () {},
    set fillStyle (v) { calls.push("fillStyle:" + v) }
  }
}

function mountBridge (opts) {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/snake")
  const ctx = fakeCtx()
  const handle = bridge.mount(container, Object.assign({
    getContext: function () { return ctx },
    getSize: function () { return { w: 320, h: 240 } }
  }, opts || {}))
  return { container: container, ctx: ctx, handle: handle }
}

test("mount 用真实引擎绘制（调用计数），得分条显示得分/最高分", function () {
  const s = mountBridge()
  assert.ok(s.ctx.calls.includes("clearRect"), "应清屏")
  assert.ok(s.ctx.calls.includes("fill"), "应画蛇身/食物")
  const scoreBar = collectByClass(s.container, "snake-score")[0]
  assert.ok(scoreBar, "应有得分条")
  assert.match(scoreBar.textContent, /得分 \d+ · 最高 \d+/)
  assert.ok(s.handle.core.view().grid, "core 应可访问")
})

test("方向按钮点击驱动 core.move，键盘注册与 unmount 对称摘除", function () {
  const listeners = {}
  const removed = []
  global.window = {
    addEventListener: function (type, fn) { (listeners[type] || (listeners[type] = [])).push(fn) },
    removeEventListener: function (type, fn) {
      const list = listeners[type] || []
      const i = list.indexOf(fn)
      if (i >= 0) list.splice(i, 1)
      removed.push(fn)
    }
  }
  try {
    const s = mountBridge()
    const dirs = []
    const move = s.handle.core.move
    s.handle.core.move = function (dir) { dirs.push(dir); return move.call(s.handle.core, dir) }
    const up = collectByClass(s.container, "game-dir").filter(function (b) { return b.textContent === "↑" })[0]
    up.fire("click")
    assert.deepEqual(dirs, ["up"])
    ;(listeners.keydown || []).forEach(function (fn) {
      fn({ key: "ArrowLeft", preventDefault: function () {} })
    })
    assert.deepEqual(dirs, ["up", "left"])
    s.handle.unmount()
    assert.equal(removed.length, 1, "unmount 应摘除同一个 keydown 监听")
    ;(listeners.keydown || []).forEach(function (fn) { fn({ key: "ArrowUp" }) })
    assert.deepEqual(dirs, ["up", "left"], "卸载后再触发不应移动")
    assert.equal(s.container.children.length, 0)
  } finally {
    delete global.window
  }
})

test("unmount 后 refresh 不再绘制", function () {
  const s = mountBridge()
  s.handle.unmount()
  const before = s.ctx.calls.length
  s.handle.refresh()
  assert.equal(s.ctx.calls.length, before)
})
