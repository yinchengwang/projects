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

/** 可控引擎桩：move 时按配置置 hasWon */
function fakeEngine (cfg) {
  const c = cfg || {}
  return {
    createInitialState: function (bestScore) {
      return {
        board: [[2, 0, 0, 0], [0, 4, 0, 0], [0, 0, 8, 0], [0, 0, 0, 16]],
        score: 0, bestScore: Number(bestScore) || 0,
        hasWon: false, isGameOver: false, keepGoing: false
      }
    },
    move: function (state) {
      if (c.winOnMove) state.hasWon = true
      return { moved: true, mergedTile: 0 }
    },
    keepGoing: function (state) { state.keepGoing = true }
  }
}

function fakeAdapter () {
  return {
    isWin: function (state) { return !!state.hasWon },
    isOver: function (state) { return !!state.isGameOver }
  }
}

function mountBridge (opts) {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/game2048")
  const ctx = fakeCtx()
  const handle = bridge.mount(container, Object.assign({
    engine: engine, adapter: adapter.getAdapter("game2048"),
    getContext: function () { return ctx },
    getSize: function () { return { width: 400, height: 400 } }
  }, opts || {}))
  return { container: container, ctx: ctx, handle: handle }
}

test("mount 后绘制调用 clearRect/fillRect 且得分条有内容", function () {
  const s = mountBridge()
  assert.ok(s.ctx.calls.includes("clearRect"), "应清屏")
  assert.ok(s.ctx.calls.includes("fillRect"), "应绘制背景/方块")
  const scoreBar = s.container.children[0]
  assert.match(scoreBar.textContent, /^得分 \d+ · 最佳 \d+$/)
  assert.ok(s.handle.core.view().grid, "core 应可访问")
})

test("unmount 后 refresh 不重绘", function () {
  const s = mountBridge()
  s.handle.unmount()
  const before = s.ctx.calls.length
  s.handle.refresh()
  assert.equal(s.ctx.calls.length, before, "unmount 后不应再绘制")
  assert.equal(s.container.children.length, 0)
})

test("mount 注册 keydown，fire 后调 core.move；unmount 摘除监听", function () {
  const listeners = {}
  const added = []
  const removed = []
  global.window = {
    addEventListener: function (type, fn) {
      ;(listeners[type] || (listeners[type] = [])).push(fn)
      added.push({ type: type, fn: fn })
    },
    removeEventListener: function (type, fn) {
      const list = listeners[type] || []
      const i = list.indexOf(fn)
      if (i >= 0) list.splice(i, 1)
      removed.push({ type: type, fn: fn })
    },
    fire: function (type, event) {
      ;(listeners[type] || []).forEach(function (fn) { fn(event) })
    }
  }
  try {
    const s = mountBridge()
    assert.equal(added.length, 1)
    assert.equal(added[0].type, "keydown")
    const dirs = []
    const move = s.handle.core.move
    s.handle.core.move = function (dir) { dirs.push(dir); return move.call(s.handle.core, dir) }
    global.window.fire("keydown", { key: "ArrowLeft", preventDefault: function () {} })
    assert.deepEqual(dirs, ["left"], "keydown 应驱动 core.move")

    s.handle.unmount()
    assert.equal(removed.length, 1)
    assert.equal(removed[0].fn, added[0].fn, "移除的应是同一个监听函数")
    global.window.fire("keydown", { key: "ArrowUp" })
    assert.deepEqual(dirs, ["left"], "unmount 后再触发不应再移动")
  } finally {
    delete global.window
  }
})

test("won 状态显示继续按钮，点击后 hasWon=false 且按钮消失", function () {
  const s = mountBridge({
    engine: fakeEngine({ winOnMove: true }), adapter: fakeAdapter()
  })
  s.handle.core.move("left", s.handle.core.state.startedAt)
  s.handle.refresh()
  const buttons = s.container.children.filter(function (node) {
    return node.textContent === "继续游戏"
  })
  assert.equal(buttons.length, 1, "won 时应显示继续游戏按钮")
  assert.equal(s.handle.core.view().hasWon, true)

  buttons[0].fire("click")
  const vm = s.handle.core.view()
  assert.equal(vm.hasWon, false)
  assert.equal(vm.status, "playing")
  assert.equal(s.container.children.filter(function (node) {
    return node.textContent === "继续游戏"
  }).length, 0, "继续后按钮应摘除")
})

// ==================== 真实引擎（shared/games/game2048.js）====================
//
// 上面几条用的是 fakeEngine，只证明「契约对上」。
// 这两条换成真实引擎：随机棋盘与真实合并规则一起跑，
// 守住「浏览器层在真实引擎下真的能开局、能走一步」。

/**
 * 真实引擎 + 固定初始棋盘。
 *
 * createInitialState 换成固定棋盘（左上两格是 2/2），
 * move 与其余导出全是真实实现 —— 这样「向左一步必然合并出 4 分」，
 * 断言不依赖随机种子。
 * @returns {object} 引擎
 */
function realEngineWithBoard () {
  return {
    createInitialState: function (bestScore) {
      const state = engine.createInitialState(bestScore)
      state.board = [[2, 2, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0]]
      state.score = 0
      state.hasWon = false
      state.isGameOver = false
      return state
    },
    move: engine.move,
    canMove: engine.canMove,
    keepGoing: engine.keepGoing,
    getTileColor: engine.getTileColor,
    getTextColor: engine.getTextColor,
    CONFIG: engine.CONFIG
  }
}

test("真实引擎：mount 即 playing，且 canvas 有绘制调用", function () {
  const s = mountBridge()
  const vm = s.handle.core.view()
  assert.equal(vm.status, "playing", "mount 后应已开局（core.reset）")
  assert.ok(s.ctx.calls.includes("clearRect"), "应清屏")
  assert.ok(s.ctx.calls.includes("fillRect"), "应绘制背景与方块")
  const filled = vm.grid.flat().filter(function (v) { return v > 0 })
  assert.ok(filled.length >= 2, "真实引擎开局应至少两个方块")
})

test("真实引擎：键盘左移后分数与棋盘都变了", function () {
  const s = mountBridge({ engine: realEngineWithBoard() })
  const before = s.handle.core.view()
  assert.equal(before.score, 0)
  s.handle.onKey({ key: "ArrowLeft", preventDefault: function () {} })
  const after = s.handle.core.view()
  assert.equal(after.score, 4, "左上 2+2 应合并得 4 分")
  assert.notDeepEqual(after.grid, before.grid, "棋盘应发生变化")
  assert.equal(after.grid[0][0], 4, "合并后的方块应落在最左格")
})
