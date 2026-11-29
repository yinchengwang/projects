"use strict"
/**
 * games-pages.test.js —— 排行榜页与历史记录页
 */

const test = require("node:test")
const assert = require("node:assert")
const path = require("node:path")

// 页面 render() 依赖 document，Node 下装最小 DOM 替身
const dom = require("./dom-stub.js")
dom.install()

const PAGE = require("../web/games/pages/leaderboard.js")
const HISTORY_PAGE = require("../web/games/pages/history.js")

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

test("排行榜页有初始 data", function () {
  assert.strictEqual(PAGE.data.title, "排行榜")
  assert.ok(Array.isArray(PAGE.data.scores))
})

test("排行榜页 render 出行", function () {
  const page = Object.assign({}, PAGE, { data: Object.assign({}, PAGE.data, {
    scores: [{ id: 1, score: 300, playedAt: 1, level: 3 }],
    stats: { best: 300, plays: 5, avg: 120, rank: 1 }
  }) })
  const node = page.render(page.data)
  assert.ok(node, "应渲染出节点")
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

test("历史页刷新后拿到数据", async function () {
  const page = Object.assign({}, HISTORY_PAGE)
  page.state = Object.assign({}, HISTORY_PAGE.data)
  page.setData = function (patch) { Object.assign(this.state, patch) }
  page.refresh = HISTORY_PAGE.refresh
  page.api = fakeApi({ history: [{ id: 1, score: 50, playedAt: 1 }] })
  await page.refresh()
  assert.strictEqual(page.state.history.length, 1)
})
