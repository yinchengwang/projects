"use strict"
/**
 * games-save-result.test.js —— 4 个游戏结算时把成绩写进数据库
 *
 * 覆盖：
 * - 贪吃蛇 / 2048 结束 → 调 saveScore，游戏名与分数正确
 * - 数独通关 → 调 saveScore，提示次数进惩罚项
 * - 数独难度不重复计（base 只表达完成度，难度全交给 level）
 * - 超时局确实扣分（timeCap 生效）
 * - 三消结束 → 调 saveScore（失败局也记一条，且不打折、用 detail.won 分类）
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

// ==================== 用时惩罚 ====================

test("贪吃蛇超时局会扣分（timeCap 生效）", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 100
  // 假装玩了 5 分钟上限 + 30 秒 → 扣 30 分
  page.__startedAt = Date.now() - (page.TIME_CAP + 30 * 1000)
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(api.calls[0].score, 70, "超时 30 秒应扣 30 分")
})

test("贪吃蛇没超时就不扣分", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 100
  page.__startedAt = Date.now() - (page.TIME_CAP - 10 * 1000)
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls[0].score, 100, "没超时不该扣分")
})

test("2048 超时局会扣分（timeCap 生效）", async function () {
  const page = createPage("pages/game2048")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 200
  page.__startedAt = Date.now() - (page.TIME_CAP + 45 * 1000)
  page.finishGame()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls[0].score, 155, "超时 45 秒应扣 45 分")
})

// ==================== 数独难度与提示惩罚 ====================

/**
 * 造一局指定难度的数独并结算。
 *
 * @param {number} level 关卡号（1-3 简单 / 4-6 中等 / 7-10 困难）
 * @param {number} hintCount 剩余提示次数（3 = 没用过提示）
 * @returns {Promise<object>} 写库的 payload
 */
async function playSudoku (level, hintCount) {
  const page = createPage("pages/sudoku")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onLevelTap(1, level, true)
  page.__game.hintCount = hintCount
  page.onWin()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1, "应写出一条成绩")
  return api.calls[0]
}

test("数独简单难度：base 只表达完成度，难度由 level 承担", async function () {
  const rec = await playSudoku(1, 3)
  // base = 100 × (1 + 0.5 × 完成度)；测试里一格没填 → 完成度 0 → base 100
  // 难度系数 = 1（简单） → 100 分
  assert.strictEqual(rec.score, 100, "简单难度一格没填应是 100 分")
  // level 记难度编号 0/1/2（不是难度系数）——
  // 系数写进 level 会让排行榜显示成「等级 1.5」，用户看不懂
  assert.strictEqual(rec.level, 0, "level 应写难度索引 0（简单）")
  assert.strictEqual(rec.detail.difficultyFactor, 1, "难度系数应另存到 detail.difficultyFactor")
})

test("数独中等难度：只乘一次难度系数，不再乘难度基数", async function () {
  const rec = await playSudoku(4, 3)
  // base 固定 100（完成度 0），难度系数 1.5（中等） → 150 分
  // 旧实现是 base 200 × level 1.5 = 300 分（难度算了两遍）
  assert.strictEqual(rec.score, 150, "中等难度应是 150 分（100 × 1.5），不是 300")
  assert.strictEqual(rec.level, 1, "level 应写难度索引 1（中等）")
  assert.strictEqual(rec.detail.difficultyFactor, 1.5, "难度系数应另存到 detail.difficultyFactor")
})

test("数独困难难度：只乘一次难度系数", async function () {
  const rec = await playSudoku(7, 3)
  // base 固定 100（完成度 0），难度系数 2（困难） → 200 分
  // 旧实现是 base 300 × level 2 = 600 分（难度算了两遍）
  assert.strictEqual(rec.score, 200, "困难难度应是 200 分（100 × 2），不是 600")
  assert.strictEqual(rec.level, 2, "level 应写难度索引 2（困难）")
  assert.strictEqual(rec.detail.difficultyFactor, 2, "难度系数应另存到 detail.difficultyFactor")
})

test("数独用掉提示要扣分并记进 hints 字段", async function () {
  const rec = await playSudoku(1, 0)
  // 用掉 3 次提示 → base 100 − 3 × 10 = 70 分
  assert.strictEqual(rec.score, 70, "用掉 3 次提示应扣 30 分")
  assert.strictEqual(rec.hints, 3, "提示次数应写进 hints 字段")
})

test("数独用掉 1 次提示扣 10 分", async function () {
  const rec = await playSudoku(1, 2)
  // 用掉 1 次提示 → 100 − 10 = 90 分
  assert.strictEqual(rec.score, 90, "用掉 1 次提示应扣 10 分")
  assert.strictEqual(rec.hints, 1, "提示次数应写进 hints 字段")
})

test("数独超时局会扣分（timeCap 生效）", async function () {
  const page = createPage("pages/sudoku")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onLevelTap(1, 1, true)
  page.__game.hintCount = 3
  // 简单难度上限 10 分钟，故意超 20 秒
  page.__startedAt = Date.now() - (10 * 60 * 1000 + 20 * 1000)
  page.onWin()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls[0].score, 80, "超时 20 秒应扣 20 分")
})

// ==================== 三消：分类而不是打折 ====================

test("三消失败局按原分写入并用 detail.won 标记（不打折）", async function () {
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
  // 失败局不打折：500 分原样写入（旧实现乘 0.5 → 250）
  assert.strictEqual(api.calls[0].score, 500, "失败局不打折，分数原样写入")
  assert.strictEqual(api.calls[0].detail.won, false, "失败局应标 detail.won = false")
})

test("三消通关局用 detail.won = true 标记且星级不进分数", async function () {
  const page = createPage("pages/match3")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.startLevel(1)
  // 第 1 关目标分 1000，步数没用完 → calculateStars 给 3 星
  page.__game.score = 1500
  page.finish("won")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  // 星级只写进 detail，不乘进分数（否则同关不同星级分差 2.5 倍）
  assert.strictEqual(api.calls[0].score, 1500, "星级不该进分数")
  assert.strictEqual(api.calls[0].detail.won, true, "通关局应标 detail.won = true")
  assert.strictEqual(api.calls[0].detail.stars, 3, "星级应写进 detail.stars")
})

test("三消成绩带关卡号（level 字段）", async function () {
  const page = createPage("pages/match3")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.startLevel(3)
  page.__game.score = 100
  page.finish("lost")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls[0].level, 3, "关卡号应写进 level 字段")
})

// ==================== 成绩字段完整性 ====================

test("数独每条成绩都带 detail.difficultyFactor（难度系数）", async function () {
  // 新记录一定能靠 difficultyFactor 认出来 —— 但老记录没有这个字段，
  // 所以渲染端不能只靠它判新旧（level === 1 仍是歧义值）。
  // 这条用例守住「写入端每次都带 difficultyFactor」，
  // 保证它继续能当审计留痕用。
  const simple = await playSudoku(1, 3)
  const medium = await playSudoku(4, 3)
  const hard = await playSudoku(7, 3)
  assert.strictEqual(simple.detail.difficultyFactor, 1)
  assert.strictEqual(medium.detail.difficultyFactor, 1.5)
  assert.strictEqual(hard.detail.difficultyFactor, 2)
  // 三个难度各自都写进 detail（不只是系数）
  assert.strictEqual(simple.detail.difficulty, 0)
  assert.strictEqual(medium.detail.difficulty, 1)
  assert.strictEqual(hard.detail.difficulty, 2)
})

test("4 个游戏的成绩都带 level 字段（不再是 NULL）", async function () {
  const snake = createPage("pages/snake")
  const snakeApi = fakeApi()
  snake.api = snakeApi
  snake.onMount()
  snake.onStart()
  snake.__game.score = 40
  snake.onGameOver()

  const g2048 = createPage("pages/game2048")
  const g2048Api = fakeApi()
  g2048.api = g2048Api
  g2048.onMount()
  g2048.onStart()
  g2048.__game.score = 128
  g2048.finishGame()

  await new Promise(function (r) { setTimeout(r, 0) })
  ;[snakeApi, g2048Api].forEach(function (api) {
    assert.strictEqual(api.calls.length, 1)
    assert.ok(api.calls[0].level !== undefined && api.calls[0].level !== null,
      "成绩必须带 level 字段，不能是 NULL")
  })
})
