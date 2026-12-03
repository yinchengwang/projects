"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function load (opts) { return harness.loadCore("shared/features/games/leaderboard").create(opts) }

const ROWS = [
  { game: "snake", user: "a", score: 300 },
  { game: "snake", user: "b", score: 300 },
  { game: "snake", user: "c", score: 100 }
]

test("view() 接收注入 seed 并算名次：同分并列、下一档跳号", function () {
  const vm = load({ seed: ROWS }).view()
  assert.equal(vm.rows[0].rank, 1)
  assert.equal(vm.rows[1].rank, 1, "同分并列第一")
  assert.equal(vm.rows[2].rank, 3, "并列后名次跳号")
})

test("refresh(game) 走真实 api.getScores/getStats，不调用不存在的 getLeaderboard", async function () {
  const calls = []
  const api = {
    getScores: function (game, limit) {
      calls.push(["getScores", game, limit])
      return Promise.resolve(ROWS)
    },
    getStats: function (game) {
      calls.push(["getStats", game])
      return Promise.resolve({ best: 300, rank: 1, plays: 12, avg: 120 })
    }
  }
  const core = load({ api: api, game: "snake" })
  const vm = await core.refresh("snake")
  assert.equal(vm.rows.length, 3)
  assert.equal(vm.stats.best, 300)
  assert.deepEqual(calls, [["getScores", "snake", 20], ["getStats", "snake"]])
  assert.equal(typeof api.getLeaderboard, "undefined", "真实 api 没有 getLeaderboard")
})

test("pick(game) 切游戏清空榜单并重新拉数据", async function () {
  const api = {
    getScores: function (g) {
      return Promise.resolve(g === "sudoku"
        ? [{ game: "sudoku", user: "d", score: 50 }]
        : ROWS.filter(function (r) { return r.game === g }))
    },
    getStats: function () { return Promise.resolve({}) }
  }
  const core = load({ api: api, seed: ROWS.concat([{ game: "sudoku", user: "d", score: 50 }]) })
  const vm = await core.pick("sudoku")
  assert.equal(vm.game, "sudoku")
  assert.equal(vm.rows.length, 1)
  assert.equal(vm.rows[0].user, "d")
})

test("view() 每次返回全新对象，外部改 rows 不污染内部", function () {
  const core = load({ seed: ROWS })
  const vm = core.view()
  assert.notStrictEqual(vm, core.view())
  vm.rows[0].rank = 999
  assert.equal(core.view().rows[0].rank, 1)
})

test("api 失败时保留旧数据不抛错，loading 归零", async function () {
  const core = load({
    seed: ROWS,
    api: {
      getScores: function () { return Promise.reject(new Error("网络错")) },
      getStats: function () { return Promise.resolve({}) }
    }
  })
  const vm = await core.refresh("snake")
  assert.equal(vm.rows.length, 3, "读表失败应保留旧榜单")
  assert.equal(vm.loading, false)
  assert.match(vm.error, /网络错/)
})

test("缺 api 且缺 seed 时抛中文错误", function () {
  assert.throws(function () { load({}) }, /leaderboard 核心需要注入 api 或 seed/)
})
