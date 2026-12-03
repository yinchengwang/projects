"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const snake = require("../../shared/games/snake.js")
const adapter = require("../../shared/games/engine-adapter.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

/** 按 data-action 找按钮（开始/暂停 同一节点，文案与 data-action 随状态切换） */
function byAction (container, name) {
  return collectByClass(container, "game-btn").filter(function (b) {
    return b.getAttribute("data-action") === name
  })[0]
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

/**
 * 假定时器：通过 opts.setInterval / opts.clearInterval 注入，
 * 全程不碰真实 100ms 定时器，用例可同步断言「有没有表」。
 */
function fakeTimers () {
  const created = []
  return {
    created: created,
    setInterval: function (cb, ms) {
      const t = { cb: cb, ms: ms, cleared: false }
      created.push(t)
      return t
    },
    clearInterval: function (t) { if (t) t.cleared = true }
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

/** 可控引擎桩：scoreOnTick 每帧加分，overOnTick 一帧即撞死（字段与真实引擎一致） */
function fakeEngine (cfg) {
  const c = cfg || {}
  return {
    Direction: snake.Direction,
    ticks: 0,
    createInitialState: function () {
      return {
        snake: [{ x: 3, y: 2 }, { x: 4, y: 2 }, { x: 5, y: 2 }],
        food: { x: 5, y: 3 },
        direction: snake.Direction.RIGHT,
        nextDirection: snake.Direction.RIGHT,
        score: 0,
        isGameOver: false,
        speed: 150
      }
    },
    setDirection: function (state, dir) { state.nextDirection = dir },
    tick: function (state) {
      this.ticks++
      if (c.scoreOnTick) state.score += c.scoreOnTick
      if (c.overOnTick) state.isGameOver = true
    },
    getGrid: function () {
      const grid = []
      for (let r = 0; r < 15; r++) {
        const row = []
        for (let col = 0; col < 20; col++) row.push(0)
        grid.push(row)
      }
      grid[2][3] = 1
      grid[2][4] = 1
      grid[2][5] = 3
      return grid
    }
  }
}

/** 棋盘上非空格子数：暂停/终局后仍应 > 0（棋盘保留） */
function occupied (vm) {
  let n = 0
  vm.grid.forEach(function (row) { row.forEach(function (v) { if (v) n++ }) })
  return n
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

test("mount 后停在 ready、无定时器、蛇静止，且三个动作按钮齐全", function () {
  const t = fakeTimers()
  const s = mountBridge({ setInterval: t.setInterval, clearInterval: t.clearInterval })
  assert.equal(s.handle.core.view().status, "ready", "未开局不应 playing")
  assert.equal(t.created.length, 0, "ready 态不应起定时器")
  assert.equal(s.handle.getTimer(), null)

  const start = byAction(s.container, "start")
  assert.ok(start, "应有开始按钮")
  assert.equal(start.textContent, "开始")
  assert.ok(String(start.className).indexOf("game-btn") >= 0, "class 沿用页面已有的 game-btn")
  const restart = byAction(s.container, "restart")
  assert.ok(restart, "应有重开按钮")
  assert.equal(restart.textContent, "重开")
  assert.ok(byAction(s.container, "pause") === undefined, "未开局时主按钮不是暂停")
})

test("点「开始」后 playing 并起表；点「暂停」停表且棋盘保留", function () {
  const t = fakeTimers()
  const s = mountBridge({ setInterval: t.setInterval, clearInterval: t.clearInterval })
  byAction(s.container, "start").fire("click")

  const playing = s.handle.core.view()
  assert.equal(playing.status, "playing")
  assert.equal(t.created.length, 1, "开局应起一个定时器")
  assert.equal(t.created[0].ms, playing.speed, "间隔取 core 的 speed")
  assert.equal(s.handle.getTimer(), t.created[0])
  assert.equal(byAction(s.container, "pause").textContent, "暂停", "进行中主按钮文案为暂停")

  // 停表后棋盘内容必须留着：暂停不是清局
  const boardBefore = occupied(s.handle.core.view())
  assert.ok(boardBefore > 0)
  byAction(s.container, "pause").fire("click")

  const paused = s.handle.core.view()
  assert.equal(paused.status, "paused")
  assert.equal(t.created[0].cleared, true, "暂停应 clearInterval")
  assert.equal(s.handle.getTimer(), null, "暂停后不应留句柄")
  assert.equal(t.created.length, 1, "暂停不应另建定时器")
  assert.equal(occupied(paused), boardBefore, "暂停应保留棋盘")
  assert.equal(byAction(s.container, "start").textContent, "继续", "暂停中主按钮文案为继续")
})

test("暂停点「继续」按当前 speed 重新起表", function () {
  const t = fakeTimers()
  const s = mountBridge({ setInterval: t.setInterval, clearInterval: t.clearInterval })
  byAction(s.container, "start").fire("click")
  byAction(s.container, "pause").fire("click")
  byAction(s.container, "start").fire("click")

  assert.equal(s.handle.core.view().status, "playing")
  assert.equal(t.created.length, 2, "继续应新建一个定时器")
  assert.equal(t.created[1].ms, s.handle.core.view().speed)
  assert.equal(t.created[0].cleared, true)
  s.handle.unmount()
})

test("点「重开」后分数归零并重新 playing、表继续走", function () {
  const t = fakeTimers()
  const s = mountBridge({
    engine: fakeEngine({ scoreOnTick: 10 }),
    adapter: adapter.getAdapter("snake"),
    setInterval: t.setInterval,
    clearInterval: t.clearInterval
  })
  byAction(s.container, "start").fire("click")
  t.created[0].cb()
  t.created[0].cb()
  assert.equal(s.handle.core.view().score, 20, "两帧后应有得分")

  byAction(s.container, "restart").fire("click")
  const vm = s.handle.core.view()
  assert.equal(vm.score, 0, "重开应分数归零")
  assert.equal(vm.status, "playing", "重开直接进入进行中")
  // 速度没变（新局回到 INITIAL_SPEED）时 syncTimer 不重建表，直接沿用旧句柄；
  // 断言的是「重开后仍有且仅有一张表在走」，而不是句柄换了人。
  const live = t.created.filter(function (x) { return !x.cleared })
  assert.equal(live.length, 1, "重开后应恰好一张表在走")
  assert.equal(s.handle.getTimer(), live[0])

  t.created[0].cb()
  assert.equal(s.handle.core.view().score, 10, "重开后的表推进的是新局")
  s.handle.unmount()
})

test("终局停表：定时器回调推进到 over 后不再留表", function () {
  const t = fakeTimers()
  const s = mountBridge({
    engine: fakeEngine({ overOnTick: true, scoreOnTick: 30 }),
    adapter: adapter.getAdapter("snake"),
    setInterval: t.setInterval,
    clearInterval: t.clearInterval
  })
  byAction(s.container, "start").fire("click")
  t.created[0].cb()
  assert.equal(s.handle.core.view().status, "over")
  assert.equal(t.created[0].cleared, true, "终局应停表")
  assert.equal(s.handle.getTimer(), null)
  assert.equal(byAction(s.container, "start").textContent, "开始", "终局主按钮回到开始")
  assert.ok(byAction(s.container, "restart"), "终局仍可重开")
})

test("autoTick:false 时 start 后也不建定时器（保留逐帧调试语义）", function () {
  const t = fakeTimers()
  const s = mountBridge({ autoTick: false, setInterval: t.setInterval, clearInterval: t.clearInterval })
  byAction(s.container, "start").fire("click")
  assert.equal(s.handle.core.view().status, "playing")
  assert.equal(t.created.length, 0, "autoTick:false 不建定时器")
  s.handle.unmount()
})

test("autoStart:true 直接开局（直达链接 / 兼容旧行为）", function () {
  const t = fakeTimers()
  const s = mountBridge({ autoStart: true, setInterval: t.setInterval, clearInterval: t.clearInterval })
  assert.equal(s.handle.core.view().status, "playing")
  assert.equal(t.created.length, 1)
  s.handle.unmount()
})

test("unmount 后无残留定时器，且不再调 core", function () {
  const t = fakeTimers()
  const s = mountBridge({ setInterval: t.setInterval, clearInterval: t.clearInterval })
  byAction(s.container, "start").fire("click")
  assert.equal(t.created.length, 1)

  const ticks = []
  const realTick = s.handle.core.tick
  s.handle.core.tick = function () { ticks.push(1); return realTick.call(s.handle.core) }

  s.handle.unmount()
  assert.equal(t.created[0].cleared, true, "unmount 应 clearInterval")
  assert.equal(s.handle.getTimer(), null)
  assert.equal(t.created.filter(function (x) { return !x.cleared }).length, 0, "不应残留未清除的定时器")

  const before = ticks.length
  s.handle.step()
  assert.equal(ticks.length, before, "卸载后不再调 core.tick")
  assert.equal(s.container.children.length, 0)
})

test("canvas 的 width/height 属性与 getSize() 一致（位图尺寸对齐坐标系）", function () {
  const s = mountBridge()
  const canvas = s.container.children.filter(function (n) {
    return n.tagName === "CANVAS"
  })[0] || collectByClass(s.container, "game-canvas")[0]
  assert.ok(canvas, "应渲染 canvas")
  assert.equal(canvas.getAttribute("width"), "320")
  assert.equal(canvas.getAttribute("height"), "240")

  // 换一组尺寸：属性必须跟着 getSize 走，不能写死
  const other = mountBridge({ getSize: function () { return { w: 400, h: 300 } } })
  const canvas2 = collectByClass(other.container, "game-canvas")[0]
  assert.equal(canvas2.getAttribute("width"), "400")
  assert.equal(canvas2.getAttribute("height"), "300")
})
