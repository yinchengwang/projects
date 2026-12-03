"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const sudoku = require("../../shared/games/sudoku.js")
const adapter = require("../../shared/games/engine-adapter.js")

function load (opts) { return harness.loadCore("shared/features/games/sudoku").create(opts) }

/** 可控引擎桩：按真实 sudoku 引擎的字段与签名 */
function fakeEngine (cfg) {
  const c = cfg || {}
  const board = []
  for (let r = 0; r < 9; r++) {
    const row = []
    for (let col = 0; col < 9; col++) row.push({ value: 0, isGiven: false, isConflict: false })
    board.push(row)
  }
  board[0][0].value = 5
  board[0][0].isGiven = true
  return {
    calls: [],
    createInitialState: function (difficulty) {
      this.calls.push(["init", difficulty])
      return {
        board: board, solution: [], cursorRow: 0, cursorCol: 0,
        difficulty: difficulty || 0, emptyCount: 80, isGameOver: false,
        selectedNumber: 1, hintCount: 3, __adapterTotalEmpty: 80
      }
    },
    placeNumber: function (state, num) {
      this.calls.push(["placeNumber", num])
      state.board[0][1].value = num
      if (c.overOnPlace) state.isGameOver = true
    },
    eraseCell: function (state) { this.calls.push(["eraseCell"]); state.board[0][1].value = 0 },
    moveCursor: function (state, dx, dy) { this.calls.push(["moveCursor", dx, dy]); state.cursorRow += dy; state.cursorCol += dx },
    setCursor: function (state, row, col) { this.calls.push(["setCursor", row, col]); state.cursorRow = row; state.cursorCol = col },
    selectNumber: function (state, num) { this.calls.push(["selectNumber", num]); state.selectedNumber = num },
    hint: function (state) { this.calls.push(["hint"]); state.hintCount--; return true },
    checkWin: function (state) {}
  }
}

test("create() 初始 status=ready，缺 engine/adapter 抛中文错误", function () {
  const core = load({ engine: sudoku, adapter: adapter.getAdapter("sudoku") })
  assert.equal(core.view().status, "ready")
  assert.throws(function () { load({ adapter: adapter.getAdapter("sudoku") }) }, /sudoku 核心需要注入 engine 与 adapter/)
  assert.throws(function () { load({ engine: sudoku }) }, /sudoku 核心需要注入 engine 与 adapter/)
})

test("start(difficulty) 用真实难度入参（0=简单不被当成假值）", function () {
  const engine = fakeEngine()
  const core = load({ engine: engine, adapter: adapter.getAdapter("sudoku") })
  const vm = core.start(0)
  assert.equal(vm.status, "playing")
  assert.deepEqual(engine.calls[0], ["init", 0])
  assert.equal(vm.cells.length, 9)
})

test("place/select 走真实引擎签名并在移动后判胜（isWin=isOver）", function () {
  const engine = fakeEngine({ overOnPlace: true })
  const core = load({ engine: engine, adapter: adapter.getAdapter("sudoku") })
  core.start(1)
  core.select(7)
  const vm = core.place(7)
  assert.deepEqual(engine.calls.slice(-2), [["selectNumber", 7], ["placeNumber", 7]])
  assert.equal(vm.status, "won")
  assert.equal(vm.won, true)
  assert.equal(vm.over, true)
})

test("cursor 移动与 erase/hint 都走真实引擎", function () {
  const engine = fakeEngine()
  const core = load({ engine: engine, adapter: adapter.getAdapter("sudoku") })
  core.start(2)
  core.moveCursor(1, 0)
  core.setCursor(3, 4)
  core.erase()
  const vm = core.hint()
  assert.deepEqual(engine.calls.slice(-4), [
    ["moveCursor", 1, 0], ["setCursor", 3, 4], ["eraseCell"], ["hint"]
  ])
  assert.equal(vm.hintCount, 2)
})

test("view() 每次返回新对象，外部改 cells 不污染内部", function () {
  const core = load({ engine: fakeEngine(), adapter: adapter.getAdapter("sudoku") })
  core.start(0)
  const vm = core.view()
  assert.notStrictEqual(vm, core.view())
  vm.cells[0][0].value = 999
  assert.equal(core.view().cells[0][0].value, 5)
})

test("真实引擎冒烟：createInitialState(0) 棋盘为 9x9 且字段可映射", function () {
  const core = load({ engine: sudoku, adapter: adapter.getAdapter("sudoku") })
  const vm = core.start(0)
  assert.equal(vm.cells.length, 9)
  assert.equal(vm.cells[0][0].row, 0)
  assert.ok(vm.emptyCount > 0)
})

test("view() 带 chapter/level 与 stars（未通关时 stars=0）", function () {
  const core = load({ engine: fakeEngine(), adapter: adapter.getAdapter("sudoku") })
  const vm = core.start(0)
  assert.equal(vm.chapter, 1)
  assert.equal(vm.level, 1)
  assert.equal(vm.stars, 0, "未通关时星级为 0（页面守卫认 vm.won && vm.stars !== undefined）")
})

test("startLevel(chapter, level) 按关卡递进难度并记住定位", function () {
  const engine = fakeEngine()
  const core = load({ engine: engine, adapter: adapter.getAdapter("sudoku") })
  core.startLevel(2, 5)
  const inits = engine.calls.filter(function (c) { return c[0] === "init" })
  assert.deepEqual(inits[inits.length - 1], ["init", 1], "4-6 关是中等难度")
  const vm = core.view()
  assert.equal(vm.chapter, 2)
  assert.equal(vm.level, 5)
})

test("真实引擎通关后 vm.won 为真且 stars > 0、chapter/level 有值", function () {
  const core = load({ engine: sudoku, adapter: adapter.getAdapter("sudoku") })
  core.startLevel(1, 1)
  // 走真实引擎的 hint() → checkWin() 通关路径（提示次数临时调高，够填满所有空格）。
  // 注意：引擎挖洞后 Ph 格仍带 isGiven=true，placeNumber 会跳过空格 —— 这是
  // shared/games/sudoku.js 自身的既有缺陷，不在本次功能类修复范围内。
  core.state.game.hintCount = 60
  let vm = core.view()
  for (let i = 0; i < 60 && !vm.won; i++) vm = core.hint()
  assert.equal(vm.won, true, "填满即通关")
  assert.ok(vm.stars > 0, "通关后星级必须 > 0（否则页面永远写不回去）")
  assert.equal(vm.chapter, 1)
  assert.equal(vm.level, 1)
})
