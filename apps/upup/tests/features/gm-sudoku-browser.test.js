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

/** 在某个节点子树里按文本找按钮 */
function findByText (node, text) {
  if (node._text === text) return node
  for (const c of (node.children || [])) {
    const found = findByText(c, text)
    if (found) return found
  }
  return null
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

/** 章节数据：与源页面 loadChapters 的结构一致（章下带 10 关） */
function chaptersFixture () {
  return [{
    id: 1, unlocked: true, totalStars: 0, maxStars: 30,
    levels: [
      { id: 1, stars: 0, unlocked: true },
      { id: 2, stars: 0, unlocked: false }
    ]
  }, { id: 2, unlocked: false, totalStars: 0, maxStars: 30, levels: [{ id: 1, stars: 0, unlocked: true }] }]
}

test("mount 默认停在章节菜单（章节/星级列表必须可见），选关后才进 play", function () {
  const s = mountBridge({ chapters: chaptersFixture() })
  // 菜单态：有章节块，没有棋盘格
  assert.equal(collectByClass(s.container, "game-chapter").length, 2, "两章都渲染")
  assert.equal(collectByClass(s.container, "game-sudoku-cell").length, 0, "菜单态不该有棋盘")
  // 点第 1 章第 1 关
  const firstLevel = collectByClass(s.container, "game-chapter")[0]
  const levelBtn = collectByClass(firstLevel, "game-btn")[0]
  levelBtn.fire("click", {})
  assert.equal(collectByClass(s.container, "game-sudoku-cell").length, 81, "选关后进入 play")
  assert.equal(s.handle.core.view().chapter, 1)
  assert.equal(s.handle.core.view().level, 1)
  // 返回章节
  findByText(s.container, "返回章节").fire("click", {})
  assert.equal(collectByClass(s.container, "game-chapter").length, 2, "返回章节后菜单重新可见")
})

test("opts.autoStart=true 时直接进 play（测试与直达链接用）", function () {
  const s = mountBridge({ autoStart: true, difficulty: 0 })
  assert.equal(collectByClass(s.container, "game-sudoku-cell").length, 81)
})

test("mount 渲染 81 格棋盘与数字键盘，class 沿用源页面", function () {
  const s = mountBridge({ autoStart: true })
  s.handle.core.start(0)
  s.handle.refresh()
  assert.equal(collectByClass(s.container, "game-sudoku-cell").length, 81)
  assert.equal(collectByClass(s.container, "game-dir").length, 9, "1-9 数字键盘")
  assert.equal(collectByClass(s.container, "fixed").length, 1)
  assert.ok(s.handle.core.view().cells)
})

test("格子点击移动光标，数字键盘填入；unmount 清空并屏蔽刷新", function () {
  const s = mountBridge({ autoStart: true })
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
