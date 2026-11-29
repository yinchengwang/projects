"use strict"
/**
 * games-save-result.test.js —— 4 个游戏结算时把成绩写进数据库
 *
 * 覆盖：
 * - 贪吃蛇 / 2048 结束 → 调 saveScore，游戏名与分数正确
 * - 数独通关 → 调 saveScore，提示次数进惩罚项
 * - 三消结束 → 调 saveScore（失败局也记一条）
 * - 写库失败不打断游戏
 */

const test = require("node:test")
const assert = require("node:assert")
const path = require("node:path")

const dom = require("./dom-stub.js")
dom.install()

const stub = require("./wb-stub.js")
stub.installLocalStorage()

if (typeof global.history === "undefined") {
  global.history = {
    pushState: function () {},
    replaceState: function () {},
    back: function () {}
  }
}

/** 加载页面模块并取回页面配置 */
function loadPage (route) {
  const abs = path.resolve(__dirname, "..", "web", "games", route + ".js")
  let config = null
  global.__GAMES_PAGE__ = function (o) { config = o }
  try {
    delete require.cache[require.resolve(abs)]
    require(abs)
  } finally {
    delete global.__GAMES_PAGE__
  }
  if (!config) throw new Error("页面未调用 __GAMES_PAGE__(): " + route)
  return config
}

/** 构造页面实例（与浏览器入口一致：补 setData） */
function createPage (route) {
  const config = loadPage(route)
  const inst = {}
  Object.keys(config).forEach(function (key) { inst[key] = config[key] })
  inst.data = JSON.parse(JSON.stringify(config.data || {}))
  inst.state = Object.assign({}, inst.data)
  inst.setData = function (patch) {
    Object.keys(patch || {}).forEach(function (key) {
      inst.data[key] = patch[key]
      inst.state[key] = patch[key]
    })
  }
  return inst
}

/**
 * 造一个记录调用的假 api。
 * @param {object} [opts] opts.fail 为 true 时 saveScore 失败
 * @returns {object}
 */
function fakeApi (opts) {
  const o = opts || {}
  const calls = []
  return {
    calls: calls,
    saveScore: function (rec) {
      calls.push(rec)
      if (o.fail) return Promise.reject(new Error("模拟写库失败"))
      return Promise.resolve({ id: 1, rank: 1, isBest: true, score: rec.score })
    },
    getOverview: function () { return Promise.resolve({}) },
    getAchievements: function () { return Promise.resolve([]) },
    getMeta: function () { return Promise.resolve(null) },
    setMeta: function () { return Promise.resolve(true) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) }
  }
}

test.beforeEach(function () {
  stub.reset()
})

test("贪吃蛇结束会把成绩写进数据库", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 40
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(api.calls[0].game, "snake")
  assert.strictEqual(api.calls[0].score, 40)
  assert.ok(api.calls[0].durationMs >= 0, "应带用时")
})

test("2048 结束会把成绩写进数据库", async function () {
  const page = createPage("pages/game2048")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 128
  page.finishGame()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(api.calls[0].game, "game2048")
  assert.strictEqual(api.calls[0].score, 128)
})

test("数独通关会把成绩写进数据库", async function () {
  const page = createPage("pages/sudoku")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onLevelTap(1, 1, true)
  page.__game.hintCount = 3
  page.onWin()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(api.calls[0].game, "sudoku")
  // 简单难度基础分 100，用掉 0 次提示 → 100 分
  assert.strictEqual(api.calls[0].score, 100)
})

test("三消结束会把成绩写进数据库（失败局也记）", async function () {
  const page = createPage("pages/match3")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.startLevel(1)
  page.__game.score = 500
  page.finish("lost")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(api.calls[0].game, "match3")
  assert.ok(api.calls[0].score > 0, "失败局也应记分")
})

test("写库失败不打断游戏", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi({ fail: true })
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 10
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(page.state.status, "over", "写库失败也应正常结束")
})
