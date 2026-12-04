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

// ==================== 真实引擎（shared/games/sudoku.js）====================
//
// 上面几条注入 fakeEngine（固定 5 在配置格），只证明契约对得上。
// 这一段换成真实引擎 + adapter.getAdapter("sudoku")：棋盘与 solution 都由引擎
// 随机生成，锁住「挖洞后的空格 isGiven 必须为 false」——上一轮修的正是它。
// 若引擎没复位 isGiven，placeNumber 会整盘 return，这里的填数用例必然变红。

/** 真实引擎挂载：engine 用模块本身 */
function realMount (opts) {
  return mountBridge(Object.assign({
    engine: sudoku,
    adapter: adapter.getAdapter("sudoku")
  }, opts || {}))
}

/** 在 vm.cells 里找第一格满足条件的格子 */
function findCell (vm, predicate) {
  for (let r = 0; r < vm.cells.length; r++) {
    for (let c = 0; c < vm.cells[r].length; c++) {
      if (predicate(vm.cells[r][c])) return { row: r, col: c, cell: vm.cells[r][c] }
    }
  }
  return null
}

test("真实引擎：opts.autoStart 未传时停在章节菜单，渲染章节列表而不是棋盘", function () {
  const s = realMount({ chapters: chaptersFixture() })
  assert.equal(s.handle.core.view().status, "ready", "未选关不该已开局")
  assert.equal(collectByClass(s.container, "game-chapter").length, 2, "章节列表必须渲染")
  assert.equal(collectByClass(s.container, "game-sudoku-cell").length, 0, "菜单态没有棋盘")
})

test("真实引擎：autoStart:true 直接按 opts.difficulty 开局并渲染 81 格", function () {
  const s = realMount({ autoStart: true, difficulty: 0 })
  const vm = s.handle.core.view()
  assert.equal(vm.status, "playing")
  assert.equal(vm.difficulty, 0, "简单难度 0 不能被当成假值丢掉")
  assert.equal(collectByClass(s.container, "game-sudoku-cell").length, 81, "棋盘 81 格")
  // 真实引擎挖洞后必然有空格子，且空格必须不带 isGiven，
  // 否则玩家一个数字都填不进去（上一轮的缺陷）。
  const empty = findCell(vm, function (cell) { return cell.value === 0 })
  assert.ok(empty, "真实引擎应留下空格子")
  assert.equal(empty.cell.isGiven, false, "挖出来的空格 isGiven 必须为 false")
  s.handle.unmount()
})

test("真实引擎：点数字键把值真填进 view().cells（锁 isGiven 缺陷不复发）", function () {
  const s = realMount({ autoStart: true, difficulty: 0 })
  const vm = s.handle.core.view()
  const target = findCell(vm, function (cell) { return cell.value === 0 && !cell.isGiven })
  assert.ok(target, "应有一格可填的空格")
  // 走在屏幕上的真实路径：点格子定位光标 → 点数字键填数
  const cells = collectByClass(s.container, "game-sudoku-cell")
  cells[target.row * 9 + target.col].fire("click")
  const moved = s.handle.core.view()
  assert.equal(moved.cursorRow, target.row)
  assert.equal(moved.cursorCol, target.col)

  // 填引擎自己 solution 里的正确值（避免触发 conflict 标记，也更像真人）
  const answer = s.handle.core.state.game.solution[target.row][target.col]
  const key = collectByClass(s.container, "game-dir").filter(function (n) {
    return n.textContent === String(answer)
  })[0]
  key.fire("click")

  const after = s.handle.core.view()
  assert.equal(after.cells[target.row][target.col].value, answer, "填数值必须落进 view().cells")
  assert.notEqual(after.cells[target.row][target.col].isConflict, true, "填对的值不该被判冲突")
  // DOM 也要跟着变：该格子重新渲染成数字
  const reCell = collectByClass(s.container, "game-sudoku-cell")[target.row * 9 + target.col]
  assert.equal(reCell.textContent, String(answer))
  s.handle.unmount()
})

test("真实引擎：给定格（isGiven）填数不生效，值保持不变", function () {
  const s = realMount({ autoStart: true, difficulty: 0 })
  const vm = s.handle.core.view()
  const given = findCell(vm, function (cell) { return cell.isGiven && cell.value !== 0 })
  assert.ok(given, "真实引擎应留下给定格")
  const original = given.cell.value

  const cells = collectByClass(s.container, "game-sudoku-cell")
  cells[given.row * 9 + given.col].fire("click")
  // 挑一个与给定值不同的数字来填，才能证明「不是本来就等于它」
  const other = original === 9 ? 1 : original + 1
  const key = collectByClass(s.container, "game-dir").filter(function (n) {
    return n.textContent === String(other)
  })[0]
  key.fire("click")

  assert.equal(s.handle.core.view().cells[given.row][given.col].value, original,
    "给定格不能被玩家覆盖")
  s.handle.unmount()
})
