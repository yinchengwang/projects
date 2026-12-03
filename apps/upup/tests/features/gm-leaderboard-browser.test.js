"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

function fakeApi (rows) {
  return {
    games: [{ key: "snake", label: "贪吃蛇" }, { key: "sudoku", label: "数独" }],
    getScores: function () { return Promise.resolve(rows) },
    getStats: function () { return Promise.resolve({ best: 300, rank: 1, plays: 12, avg: 120 }) }
  }
}

test("mount 渲染榜单行与名次（同分并列/跳号），class 沿用源页面", async function () {
  const container = global.document.createElement("div")
  const api = fakeApi([
    { game: "snake", user: "a", score: 300 },
    { game: "snake", user: "b", score: 300 },
    { game: "snake", user: "c", score: 100 }
  ])
  const handle = harness.loadBrowser("shared/features/games/leaderboard").mount(container, { api: api, games: api.games })
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.equal(collectByClass(container, "game-rank-row").length, 3)
  const ranks = collectByClass(container, "game-rank-no").map(function (n) { return n.textContent })
  assert.deepEqual(ranks, ["1", "1", "3"])
  assert.equal(collectByClass(container, "is-top").length, 2)
  assert.match(container.textContent, /最高 300 分/)
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("下拉切换游戏后重新拉榜", async function () {
  const container = global.document.createElement("div")
  const picked = []
  const api = {
    games: [{ key: "snake", label: "贪吃蛇" }, { key: "sudoku", label: "数独" }],
    getScores: function (g) {
      picked.push(g)
      return Promise.resolve(g === "sudoku" ? [{ game: "sudoku", score: 50 }] : [])
    },
    getStats: function () { return Promise.resolve({}) }
  }
  harness.loadBrowser("shared/features/games/leaderboard").mount(container, { api: api, games: api.games })
  await new Promise(function (r) { setTimeout(r, 0) })
  const select = collectByClass(container, "game-select")[0]
  select.fire("change", { currentTarget: { value: "sudoku" } })
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.deepEqual(picked, ["snake", "sudoku"])
  assert.equal(collectByClass(container, "game-rank-row").length, 1)
})

test("读榜失败：渲染错误提示，不伪装成「还没有成绩」", async function () {
  const container = global.document.createElement("div")
  const api = {
    getScores: function () { return Promise.reject(new Error("数据库不可用")) },
    getStats: function () { return Promise.resolve({}) }
  }
  const handle = harness.loadBrowser("shared/features/games/leaderboard").mount(container, { api: api })
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.equal(collectByClass(container, "empty").length, 1)
  assert.ok(container.textContent.indexOf("榜单读取失败") >= 0, "应提示读取失败")
  assert.ok(container.textContent.indexOf("数据库不可用") >= 0, "应带上具体原因")
  assert.equal(container.textContent.indexOf("还没有成绩"), -1, "不能渲染成空数据")
  handle.unmount()
})
