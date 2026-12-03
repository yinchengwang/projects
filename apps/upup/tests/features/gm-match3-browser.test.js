"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const match3 = require("../../shared/games/match3.js")
const adapter = require("../../shared/games/engine-adapter.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

/** 固定棋盘避免随机宝石影响 DOM 断言 */
function fakeEngine () {
  const board = []
  for (let r = 0; r < 9; r++) {
    const row = []
    for (let c = 0; c < 9; c++) {
      row.push({ gem: (r + c) % 6, special: null, obstacle: null, element: null, obstacleHp: 0, locked: false })
    }
    board.push(row)
  }
  return {
    BOARD_SIZE: 9, ELEMENT_INFO: match3.ELEMENT_INFO,
    OBSTACLE_INFO: match3.OBSTACLE_INFO, GEM_COLORS: match3.GEM_COLORS,
    createGameState: function (level) {
      return {
        level: level, chapter: 1, board: board, moves: 25, maxMoves: 25,
        score: 0, goals: [{ type: "score", target: 1000, current: 0 }],
        status: "playing", stars: 0, snails: []
      }
    },
    isValidSwap: function () { return true },
    doSwap: function () {},
    findMatches: function () { return [] },
    calculateScore: function (n) { return n * 10 },
    dropGems: function () {},
    getChapterByLevel: match3.getChapterByLevel,
    getLevelConfig: match3.getLevelConfig,
    checkGoalsComplete: function () { return false },
    calculateStars: function () { return 3 }
  }
}

function mountBridge (opts) {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/match3")
  const handle = bridge.mount(container, Object.assign({
    engine: fakeEngine(), adapter: adapter.getAdapter("match3")
  }, opts || {}))
  return { container: container, handle: handle }
}

test("mount 渲染 81 格棋盘与目标条，class 沿用源页面", function () {
  const s = mountBridge()
  s.handle.core.start(1)
  s.handle.refresh()
  assert.equal(collectByClass(s.container, "game-match3-cell").length, 81)
  assert.equal(collectByClass(s.container, "game-goals").length, 1)
  assert.match(s.container.textContent, /第 1 关/)
})

test("两段式点选交换：点两格后 moves 减一，unmount 清空", function () {
  const s = mountBridge()
  s.handle.core.start(1)
  s.handle.refresh()
  const cells = collectByClass(s.container, "game-match3-cell")
  cells[0].fire("click")
  assert.equal(collectByClass(s.container, "selected").length, 1)
  cells[1].fire("click")
  assert.equal(s.handle.core.view().moves, 24)
  assert.equal(collectByClass(s.container, "selected").length, 0)
  s.handle.unmount()
  assert.equal(s.container.children.length, 0)
})
