"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const sudoku = require("../../shared/games/sudoku.js")
const adapter = require("../../shared/games/engine-adapter.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

/** 用真实引擎但固定桩棋盘，避免随机挖洞影响 DOM 断言 */
function fakeEngine () {
  const board = []
  for (let r = 0; r < 9; r++) {
    const row = []
    for (let c = 0; c < 9; c++) row.push({ value: 0, isGiven: false, isConflict: false })
    board.push(row)
  }
  board[0][0].value = 5
  board[0][0].isGiven = true
  return {
    Direction: sudoku.Direction,
    SUDOKU_CONFIG: sudoku.SUDOKU_CONFIG,
    createInitialState: function (d) {
      return {
        board: board, solution: [], cursorRow: 0, cursorCol: 0,
        difficulty: d || 0, emptyCount: 80, isGameOver: false,
        selectedNumber: 1, hintCount: 3, __adapterTotalEmpty: 80
      }
    },
    placeNumber: function (s, n) { s.board[s.cursorRow][s.cursorCol].value = n },
    eraseCell: function (s) { s.board[s.cursorRow][s.cursorCol].value = 0 },
    moveCursor: function (s, dx, dy) { s.cursorCol += dx; s.cursorRow += dy },
    setCursor: function (s, r, c) { s.cursorRow = r; s.cursorCol = c },
    selectNumber: function (s, n) { s.selectedNumber = n },
    hint: function (s) { s.hintCount--; return true }
  }
}

function mountBridge (opts) {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/sudoku")
  const handle = bridge.mount(container, Object.assign({
    engine: fakeEngine(), adapter: adapter.getAdapter("sudoku")
  }, opts || {}))
  return { container: container, handle: handle }
}

test("mount 渲染 81 格棋盘与数字键盘，class 沿用源页面", function () {
  const s = mountBridge()
  s.handle.core.start(0)
  s.handle.refresh()
  assert.equal(collectByClass(s.container, "game-sudoku-cell").length, 81)
  assert.equal(collectByClass(s.container, "game-dir").length, 9, "1-9 数字键盘")
  assert.equal(collectByClass(s.container, "fixed").length, 1)
  assert.ok(s.handle.core.view().cells)
})

test("格子点击移动光标，数字键盘填入；unmount 清空并屏蔽刷新", function () {
  const s = mountBridge()
  s.handle.core.start(0)
  s.handle.refresh()
  const cells = collectByClass(s.container, "game-sudoku-cell")
  cells[1].fire("click")
  assert.equal(s.handle.core.view().cursorCol, 1)
  const key = collectByClass(s.container, "game-dir").filter(function (n) { return n.textContent === "7" })[0]
  key.fire("click")
  assert.equal(s.handle.core.view().cells[0][1].value, 7)
  s.handle.unmount()
  assert.equal(s.container.children.length, 0)
  s.handle.refresh()
  assert.equal(s.container.children.length, 0)
})
