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

/** 固定棋盘避免随机宝石影响 DOM 断言；matches 可注入首轮匹配 */
function fakeEngine (cfg) {
  const c = cfg || {}
  const board = []
  for (let r = 0; r < 9; r++) {
    const row = []
    for (let c2 = 0; c2 < 9; c2++) {
      row.push({ gem: (r + c2) % 6, special: null, obstacle: null, element: null, obstacleHp: 0, locked: false })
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
        status: "playing", stars: 0, snails: [], collected: {}
      }
    },
    isValidSwap: function () { return true },
    doSwap: function (b, p1, p2) {
      const a = p1.split(",").map(Number)
      const d = p2.split(",").map(Number)
      const tmp = b[a[0]][a[1]]
      b[a[0]][a[1]] = b[d[0]][d[1]]
      b[d[0]][d[1]] = tmp
    },
    findMatches: function () { return c.matches || [] },
    calculateScore: function (n) { return n * 10 },
    dropGems: function () {},
    getChapterByLevel: match3.getChapterByLevel,
    getLevelConfig: match3.getLevelConfig,
    checkGoalsComplete: function () { return false },
    calculateStars: function () { return 3 }
  }
}

function mountBridge (opts, engineCfg) {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/match3")
  const handle = bridge.mount(container, Object.assign({
    engine: fakeEngine(engineCfg), adapter: adapter.getAdapter("match3")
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

test("两段式点选交换：无效交换回弹不扣步；有匹配才扣一步。unmount 清空", function () {
  const s = mountBridge()
  s.handle.core.start(1)
  s.handle.refresh()
  let cells = collectByClass(s.container, "game-match3-cell")
  cells[0].fire("click")
  assert.equal(collectByClass(s.container, "selected").length, 1)
  cells[1].fire("click")
  assert.equal(s.handle.core.view().moves, 25, "无匹配的交换应回弹且不扣步")
  assert.equal(collectByClass(s.container, "selected").length, 0)
  s.handle.unmount()
  assert.equal(s.container.children.length, 0)

  // 有匹配时才完成回合、扣一步
  const m = mountBridge({}, { matches: [{ cells: ["0,0", "0,1", "0,2"], direction: "h" }] })
  m.handle.core.start(1)
  m.handle.refresh()
  cells = collectByClass(m.container, "game-match3-cell")
  cells[0].fire("click")
  cells[1].fire("click")
  assert.equal(m.handle.core.view().moves, 24, "有效交换才扣步")
  m.handle.unmount()
})

// ==================== 真实引擎（shared/games/match3.js）====================
//
// 上面两条注入 fakeEngine（固定棋盘 + 可控 matches），只证明契约对得上。
// 这一段换成真实引擎 + adapter.getAdapter("match3")：findMatches / doSwap /
// dropGems / calculateScore 全是真实现，只把棋盘换成可断言的固定局面
// （真实 createGameState 的棋盘是随机的，无法写死断言）。
// 锁住 Task 13 修的「无效交换要回弹且不扣步」。

/**
 * 真实引擎 + 固定棋盘。
 * 除 createGameState 外全部导出逐字转发模块本身 —— 匹配、交换、下落都是真实现。
 * @param {Array<Array<object>>} board 固定棋盘（缺省用模块自带的随机棋盘）
 * @returns {object} 引擎
 */
function realEngine (board) {
  const engine = {
    createGameState: function (level, earnedStars, unlockedChapters) {
      const state = match3.createGameState(level, earnedStars, unlockedChapters)
      if (board) state.board = board.map(function (row) {
        return row.map(function (cell) { return Object.assign({}, cell) })
      })
      return state
    }
  }
  Object.keys(match3).forEach(function (key) {
    if (key !== "createGameState") engine[key] = match3[key]
  })
  return engine
}

/**
 * 无匹配的固定棋盘：gem = (r+c) % 6，行列都没有三连。
 * 复制一份返回，避免用例之间互相污染。
 * @returns {Array<Array<object>>}
 */
function stripedBoard () {
  const board = []
  for (let r = 0; r < 9; r++) {
    const row = []
    for (let c = 0; c < 9; c++) row.push(match3.createGemCell((r + c) % 6))
    board.push(row)
  }
  return board
}

/**
 * 一次交换就能成三连的固定棋盘：
 * (0,0)=1 (0,1)=2 (0,2)=1，(1,1)=1 → 交换 (0,1)↔(1,1) 后首行变成 1,1,1。
 * 初始局面必须无匹配（用例里会用真实 findMatches 复核）。
 * @returns {Array<Array<object>>}
 */
function swappableBoard () {
  const board = stripedBoard()
  board[0][0].gem = 1
  board[0][1].gem = 2
  board[0][2].gem = 1
  board[1][1].gem = 1
  return board
}

/** 真实引擎挂载 */
function realMount (board, opts) {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/match3")
  const handle = bridge.mount(container, Object.assign({
    engine: realEngine(board),
    adapter: adapter.getAdapter("match3")
  }, opts || {}))
  return { container: container, handle: handle }
}

test("真实引擎：mount 后从第 1 关开局，81 格且处于 playing", function () {
  const s = realMount()
  const vm = s.handle.core.view()
  assert.equal(vm.status, "playing", "mount 即开局（本层没有菜单态）")
  assert.equal(vm.level, 1, "默认从第 1 关开始")
  assert.equal(vm.chapterName, "魔法森林", "第 1 关属第 1 章")
  assert.equal(vm.cells.length, 81, "9x9 拍平后 81 格")
  assert.equal(vm.maxMoves, 25, "第 1 关步数取真实关卡配置")
  assert.equal(collectByClass(s.container, "game-match3-cell").length, 81, "DOM 也是 81 格")
  assert.ok(vm.cells.some(function (c) { return c.hasGem }), "真实棋盘应有宝石")
  s.handle.unmount()
})

test("真实引擎：swap 后 view().cells 真的变了，且扣一步", function () {
  const board = swappableBoard()
  // 先确认初始局面真的没有匹配（否则用例前提就不成立）
  assert.equal(match3.findMatches(board).length, 0, "固定棋盘开局不应自带匹配")
  const s = realMount(board)
  const before = s.handle.core.view().cells.map(function (c) { return c.gem })
  assert.equal(before.length, 81)

  const vm = s.handle.core.swap("0,1", "1,1")
  assert.equal(vm.status, "playing", "消除后仍有步数，未结束")
  assert.equal(vm.moves, 24, "有效交换扣一步")
  assert.ok(vm.score > 0, "真实 calculateScore 应加分")
  const after = vm.cells.map(function (c) { return c.gem })
  assert.notDeepEqual(after, before, "棋盘必须真的变化，而不是 fake 的固定返回")
  s.handle.unmount()
})

test("真实引擎：无匹配的交换回弹 —— 步数不变、棋盘恢复原状（锁 Task 13 缺陷）", function () {
  const board = stripedBoard()
  assert.equal(match3.findMatches(board).length, 0, "前提：条纹棋盘无匹配")
  const s = realMount(board)
  const before = s.handle.core.view()
  assert.equal(before.moves, 25)

  const vm = s.handle.core.swap("0,0", "0,1")
  assert.equal(vm.moves, 25, "无效交换不扣步")
  assert.equal(vm.score, 0, "无效交换不加分")
  assert.deepEqual(
    vm.cells.map(function (c) { return c.gem }),
    before.cells.map(function (c) { return c.gem }),
    "棋盘必须回弹到原状"
  )
  assert.equal(vm.selected, "", "选中态要清掉")
  s.handle.unmount()
})
