"use strict"
/**
 * games-pages.test.js —— 排行榜页与历史记录页
 */

const test = require("node:test")
const assert = require("node:assert")

// 页面 render() 依赖 document，Node 下装最小 DOM 替身
const dom = require("./dom-stub.js")
dom.install()

const PAGE = require("../../client/games/pages/leaderboard.js")
const HISTORY_PAGE = require("../../client/games/pages/history.js")
const common = require("../../client/games/pages/common.js")

/** 假 api */
function fakeApi (payload) {
  const p = payload || {}
  return {
    getScores: function () { return Promise.resolve(p.scores || []) },
    getStats: function () { return Promise.resolve(p.stats || {}) },
    getHistory: function () { return Promise.resolve(p.history || []) },
    getOverview: function () { return Promise.resolve(p.overview || {}) }
  }
}

/**
 * 递归收集指定 class 的节点的文本。
 * @param {object} node
 * @param {string} cls
 * @returns {Array<string>}
 */
function textsOfClass (node, cls) {
  const out = []
  const walk = function (n) {
    if (!n) return
    if (n.className === cls) out.push(n.textContent)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

test("排行榜页有初始 data", function () {
  assert.strictEqual(PAGE.data.title, "排行榜")
  assert.ok(Array.isArray(PAGE.data.scores))
})

test("排行榜页 render 出行", function () {
  const page = Object.assign({}, PAGE, { data: Object.assign({}, PAGE.data, {
    // level 的语义是「关卡 / 难度编号」，三消记关卡号 → 显示「第 3 关」
    scores: [{ id: 1, game: "match3", score: 300, playedAt: new Date(2026, 0, 5, 9, 8).getTime(), level: 3 }],
    stats: { best: 300, plays: 5, avg: 120, rank: 1 }
  }) })
  const node = page.render(page.data)
  assert.ok(node, "应渲染出节点")
  // 不只是「有节点」：内容要对
  const text = node.textContent
  assert.ok(text.indexOf("300") >= 0, "应显示分数：" + text.slice(0, 200))
  assert.ok(text.indexOf("1-05 09:08") >= 0, "应显示格式化时间：" + text.slice(0, 200))
  assert.ok(text.indexOf("第 3 关") >= 0, "应显示关卡号：" + text.slice(0, 200))
  assert.ok(text.indexOf("第 1 名") >= 0, "应显示我的名次：" + text.slice(0, 200))
})

test("排行榜页并列分数的名次是 1、1、3", function () {
  const page = Object.assign({}, PAGE, { data: Object.assign({}, PAGE.data, {
    scores: [
      { id: 1, score: 300 },
      { id: 2, score: 300 },
      { id: 3, score: 200 }
    ]
  }) })
  const node = page.render(page.data)
  // 同分并列同号，下一档跳号
  assert.deepStrictEqual(textsOfClass(node, "game-rank-no"), ["1", "1", "3"])
})

test("排行榜页空态时给出提示", function () {
  const page = Object.assign({}, PAGE, { data: Object.assign({}, PAGE.data, { scores: [], stats: {} }) })
  const text = page.render(page.data).textContent
  assert.ok(text.indexOf("还没有成绩") >= 0, "应有空态提示：" + text.slice(0, 200))
})

test("排行榜页读表中时显示加载提示", function () {
  const page = Object.assign({}, PAGE, { data: Object.assign({}, PAGE.data, { scores: [], stats: {}, loading: true }) })
  const text = page.render(page.data).textContent
  assert.ok(text.indexOf("读表中") >= 0, "应有加载提示：" + text.slice(0, 200))
})

test("排行榜页刷新后拿到数据", async function () {
  const page = Object.assign({}, PAGE)
  page.state = Object.assign({}, PAGE.data)
  page.setData = function (patch) { Object.assign(this.state, patch) }
  page.refresh = PAGE.refresh
  page.api = fakeApi({ scores: [{ id: 1, score: 100 }], stats: { best: 100 } })
  await page.refresh()
  assert.strictEqual(page.state.scores.length, 1)
  assert.strictEqual(page.state.stats.best, 100)
})

test("历史页有初始 data", function () {
  assert.strictEqual(HISTORY_PAGE.data.title, "历史记录")
  assert.ok(Array.isArray(HISTORY_PAGE.data.history))
})

test("历史页 render 出行且游戏名用中文标签", function () {
  const page = Object.assign({}, HISTORY_PAGE, { data: Object.assign({}, HISTORY_PAGE.data, {
    history: [{
      id: 1,
      game: "game2048",
      score: 50,
      playedAt: new Date(2026, 0, 5, 9, 8).getTime(),
      durationMs: 65000
    }]
  }) })
  const node = page.render(page.data)
  assert.ok(node, "应渲染出节点")
  const text = node.textContent
  assert.ok(text.indexOf("1-05 09:08") >= 0, "应显示格式化时间：" + text.slice(0, 200))
  assert.ok(text.indexOf("2048") >= 0, "应显示中文游戏名：" + text.slice(0, 200))
  assert.ok(text.indexOf("game2048") < 0, "不应显示原始 key：" + text.slice(0, 200))
  assert.ok(text.indexOf("用时 1:05") >= 0, "应显示用时：" + text.slice(0, 200))
})

test("历史页缺 playedAt 时不出现 NaN", function () {
  const page = Object.assign({}, HISTORY_PAGE, { data: Object.assign({}, HISTORY_PAGE.data, {
    history: [{ id: 1, game: "snake", score: 10, playedAt: undefined, durationMs: 1000 }]
  }) })
  const text = page.render(page.data).textContent
  assert.ok(text.indexOf("NaN") < 0, "缺 playedAt 不应出现 NaN：" + text.slice(0, 200))
})

test("历史页 playedAt 是非法日期时不出现 NaN", function () {
  const page = Object.assign({}, HISTORY_PAGE, { data: Object.assign({}, HISTORY_PAGE.data, {
    history: [{ id: 1, game: "snake", score: 10, playedAt: "不是时间", durationMs: 1000 }]
  }) })
  const text = page.render(page.data).textContent
  // new Date("不是时间") 是 Invalid Date，getMonth() 返回 NaN
  assert.ok(text.indexOf("NaN") < 0, "非法时间不应出现 NaN：" + text.slice(0, 200))
})

test("历史页空态时给出提示", function () {
  const page = Object.assign({}, HISTORY_PAGE, { data: Object.assign({}, HISTORY_PAGE.data, { history: [] }) })
  const text = page.render(page.data).textContent
  assert.ok(text.indexOf("还没有记录") >= 0, "应有空态提示：" + text.slice(0, 200))
})

test("历史页刷新后拿到数据", async function () {
  const page = Object.assign({}, HISTORY_PAGE)
  page.state = Object.assign({}, HISTORY_PAGE.data)
  page.setData = function (patch) { Object.assign(this.state, patch) }
  page.refresh = HISTORY_PAGE.refresh
  page.api = fakeApi({ history: [{ id: 1, score: 50, playedAt: 1 }] })
  await page.refresh()
  assert.strictEqual(page.state.history.length, 1)
})

// ==================== level 文案（common.levelSuffix） ====================

test("levelSuffix：数独 level 1 是歧义值，返回空串", function () {
  // 新语义下 1 = 中等，旧语义下 1 = 简单系数 —— 无法区分，宁可少显示
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 1 }), "")
})

test("levelSuffix：数独老数据（系数语义）不硬编难度名", function () {
  // 1.5 在两种语义下都不是合法索引 → 空串
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 1.5 }), "")
  // 越界值同样空串
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 7 }), "")
  // 2 两种语义都是困难 → 可以显示
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 2 }), " · 难度 困难")
  // 0 只可能来自新语义（简单）
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 0 }), " · 难度 简单")
})

test("levelSuffix：数独新数据（索引语义）显示对应难度名", function () {
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 0 }), " · 难度 简单")
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 2 }), " · 难度 困难")
  // 歧义值 1 不显示
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: 1 }), "")
})

test("levelSuffix：贪吃蛇 / 2048 的 level 是噪音，不显示", function () {
  assert.strictEqual(common.levelSuffix({ game: "snake", level: 1 }), "")
  assert.strictEqual(common.levelSuffix({ game: "game2048", level: 1 }), "")
})

test("levelSuffix：三消显示关卡号", function () {
  assert.strictEqual(common.levelSuffix({ game: "match3", level: 3 }), " · 第 3 关")
})

test("levelSuffix：缺 level 或缺整条记录时返回空串", function () {
  assert.strictEqual(common.levelSuffix({ game: "sudoku" }), "")
  assert.strictEqual(common.levelSuffix({ game: "sudoku", level: null }), "")
  assert.strictEqual(common.levelSuffix(null), "")
})
