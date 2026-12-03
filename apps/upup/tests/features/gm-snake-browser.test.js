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

/** 记录 setInterval / clearInterval 的假定时器（不依赖真实的 100ms 间隔） */
function withFakeTimers (fn) {
  const realSet = global.setInterval
  const realClear = global.clearInterval
  const timers = []
  global.setInterval = function (cb, ms) {
    const t = { cb: cb, ms: ms, cleared: false }
    timers.push(t)
    return t
  }
  global.clearInterval = function (t) { if (t) t.cleared = true }
  try {
    return fn(timers)
  } finally {
    global.setInterval = realSet
    global.clearInterval = realClear
  }
}

test("mount 后按 core.view().speed 起 tick 定时器，unmount 后停表且不再调 core", function () {
  withFakeTimers(function (timers) {
    const bridge = harness.loadBrowser("shared/features/games/snake")
    const container = global.document.createElement("div")
    const handle = bridge.mount(container, { getContext: function () { return fakeCtx() } })
    assert.equal(timers.length, 1, "playing 态应起一个定时器")
    assert.equal(timers[0].ms, handle.core.view().speed, "间隔取 core 的速度")

    // 用暴露的 step 直接推进，避免真实定时器
    const ticks = []
    const realTick = handle.core.tick
    handle.core.tick = function () { ticks.push(1); return realTick.call(handle.core) }
    timers[0].cb()
    assert.equal(ticks.length, 1, "定时器回调应推进一帧")

    handle.unmount()
    assert.equal(timers[0].cleared, true, "unmount 应 clearInterval")
    const before = ticks.length
    handle.step()
    assert.equal(ticks.length, before, "卸载后不再调 core.tick")
    assert.equal(container.children.length, 0)
  })
})

test("over 后停表；opts.autoTick=false 时完全不建定时器", function () {
  withFakeTimers(function (timers) {
    const bridge = harness.loadBrowser("shared/features/games/snake")
    const container = global.document.createElement("div")
    const handle = bridge.mount(container, { getContext: function () { return fakeCtx() } })
    const afterOver = []
    const realTick = handle.core.tick
    // 第二次推进就撞死：状态转 over 后定时器必须停
    let n = 0
    handle.core.tick = function () {
      n++
      const vm = realTick.call(handle.core)
      if (n === 1) {
        handle.core.state.status = "over"
        return Object.assign({}, vm, { status: "over" })
      }
      afterOver.push(1)
      return vm
    }
    timers[0].cb()
    assert.equal(timers[0].cleared, true, "终局应停表")
    handle.unmount()

    const container2 = global.document.createElement("div")
    const quiet = bridge.mount(container2, { getContext: function () { return fakeCtx() }, autoTick: false })
    assert.equal(timers.length, 1, "autoTick:false 不建定时器")
    quiet.step()
    quiet.unmount()
  })
})
