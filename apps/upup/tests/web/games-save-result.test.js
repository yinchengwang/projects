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
  const abs = path.resolve(__dirname, "..", "..", "client", "games", route + ".js")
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
 * @param {object} [opts] opts.fail 为 true 时 saveScore 失败；
 *   opts.stats 为 getStats 的返回值（默认最高分 0）；
 *   opts.noStats 为 true 时**不提供** getStats（模拟接口不存在）
 * @returns {object}
 */
function fakeApi (opts) {
  const o = opts || {}
  const calls = []
  const api = {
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
  if (!o.noStats) {
    api.getStats = function (game) {
      return Promise.resolve(o.stats || { game: game, best: 0, plays: 0, avg: 0, rank: 1 })
    }
  }
  return api
}

test.beforeEach(function () {
  stub.reset()
  // achievements.setApi 写的是模块级单例，stub.reset() 清不掉它 ——
  // 上一条用例注入的假 api 会漏进下一条，让「写了几次」的计数对不上。
  // 每条用例都从「没注入 api」开始，注入由用例自己负责。
  require("../../shared/games/achievements.js").setApi(null)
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

// ==================== 成就写库失败可自愈 ====================

/**
 * 造一个「写库先失败一次、之后成功」的假 api。
 *
 * 模拟「DB 短暂不可用 / 磁盘满 / 服务重启」。
 * @param {Array<string>} written 记录写入的成就 id
 * @returns {object} 假 api
 */
function flakyAchApi (written) {
  let failNext = true
  return {
    unlockAchievement: function (id) {
      written.push(id)
      if (failNext) {
        failNext = false
        return Promise.reject(new Error("模拟写库失败"))
      }
      return Promise.resolve(true)
    }
  }
}

/**
 * 只触发「game2048_reach_4096」这一条规则的事件。
 *
 * 用它而不是 snake.gameOver —— 页面（snake.js）在结算时也会
 * evaluate({ type: 'snake.gameOver' })，那些调用会混进同一条计数里。
 *
 * 注意 tileValue 4096 会同时命中 game2048_reach_2048 与 game2048_reach_4096
 * 两条规则（2048 达成 + 数值狂人），所以下面按 id 过滤后再计数 ——
 * 只数自己关心的那一条，不受另一条规则影响。
 */
const ACH_EVENT = { type: "game2048.merge", tileValue: 4096 }
const ACH_ID = "game2048_reach_4096"

/** 只数某个成就 id 的写入次数 */
function countOf (written, id) {
  return written.filter(function (x) { return x === id }).length
}

test("成就写库失败后，下次触发同一规则会补写成功（成就不会永远不亮）", async function () {
  const achievements = require("../../shared/games/achievements.js")
  const gameStorage = require("../../shared/games/storage.js")

  const written = []
  achievements.setApi(flakyAchApi(written))

  // 第 1 次触发：本地解锁了，但写库失败（静默吞掉）
  const first = achievements.evaluate(ACH_EVENT)
  assert.ok(first.some(function (a) { return a.id === ACH_ID }),
    "第 1 次应新解锁 " + ACH_ID)
  await new Promise(function (r) { setTimeout(r, 0) })

  // 本地已解锁，但数据库里没有
  assert.strictEqual(gameStorage.isAchievementUnlocked(ACH_ID), true,
    "本地应已解锁")
  assert.strictEqual(countOf(written, ACH_ID), 1, "第 1 次应写过一次库")

  // 第 2 次触发同一规则：本地已解锁（幂等 → 返回 null），
  // 但**仍必须补写数据库** —— 否则这个成就永远停在「本地有、DB 无」，
  // 首页只读 DB → 成就墙上永远不亮、解锁数永远少 1
  const second = achievements.evaluate(ACH_EVENT)
  assert.ok(!second.some(function (a) { return a.id === ACH_ID }),
    "第 2 次不应再算「新解锁」")
  await new Promise(function (r) { setTimeout(r, 0) })

  assert.strictEqual(countOf(written, ACH_ID), 2,
    "第 2 次命中同一规则必须再补写一次数据库")

  achievements.setApi(null)
})

test("成就补写是幂等的：写库失败后补写成功，不会产生重复的本地记录", async function () {
  const achievements = require("../../shared/games/achievements.js")
  const gameStorage = require("../../shared/games/storage.js")

  const written = []
  achievements.setApi(flakyAchApi(written))

  achievements.evaluate(ACH_EVENT)
  await new Promise(function (r) { setTimeout(r, 0) })
  achievements.evaluate(ACH_EVENT)
  await new Promise(function (r) { setTimeout(r, 0) })

  // 本地只应有一条 —— 补写只碰数据库，不重复插本地
  const local = gameStorage.getAchievements().unlocked
    .filter(function (a) { return a.id === ACH_ID })
  assert.strictEqual(local.length, 1, "本地不应出现重复的解锁记录")
  // 数据库侧被写了两次 —— 但服务端 unlockAchievement 先查后插，是幂等的
  assert.strictEqual(countOf(written, ACH_ID), 2, "每次命中都补写一次")

  achievements.setApi(null)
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

// ==================== 结算幂等：一局只写一条成绩 ====================
//
// 不加幂等守卫时，一局能写多条成绩 —— 排行榜出现重复行、
// plays 虚高、名次错乱，直接命中「排行榜是我的核心诉求」。

test("贪吃蛇结算调两次只写一条成绩", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 40
  page.onGameOver()
  page.onGameOver()
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1,
    "同一局结算多次只能写一条成绩，实际写了 " + api.calls.length + " 条")
})

test("2048 结算调两次只写一条成绩", async function () {
  const page = createPage("pages/game2048")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 128
  page.finishGame()
  page.finishGame()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1,
    "同一局结算多次只能写一条成绩，实际写了 " + api.calls.length + " 条")
})

test("2048 达成胜利后反复点「结束本局」只写一条成绩", async function () {
  // 这是**真实用户可达**的路径：
  // finishGame() 置 status="over"，但 hasWon 仍为 true，
  // render() 里「结束本局」按钮还会渲染出来 → 用户可以反复点。
  const page = createPage("pages/game2048")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 2048
  page.__game.hasWon = true
  page.onEndWin()
  page.onEndWin()
  page.onEndWin()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1,
    "反复点「结束本局」只能写一条成绩，实际写了 " + api.calls.length + " 条")
})

test("数独通关结算调两次只写一条成绩", async function () {
  const page = createPage("pages/sudoku")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onLevelTap(1, 1, true)
  page.__game.hintCount = 3
  page.onWin()
  page.onWin()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1,
    "同一关结算多次只能写一条成绩，实际写了 " + api.calls.length + " 条")
})

test("三消结算调两次只写一条成绩", async function () {
  const page = createPage("pages/match3")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.startLevel(1)
  page.__game.score = 500
  page.finish("lost")
  page.finish("lost")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1,
    "同一关结算多次只能写一条成绩，实际写了 " + api.calls.length + " 条")
})

test("换一局后又能正常写一条成绩（幂等不是永久封禁）", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi()
  page.api = api
  page.onMount()
  page.onStart()
  page.__game.score = 40
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  // 新一局 = 新的 state 对象
  page.onStart()
  page.__game.score = 60
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 2, "两局应写两条成绩")
})

// ==================== 最高分以数据库为准 ====================
//
// 迁移后老 localStorage 键已被删掉（数据进了数据库）。
// 游戏页如果还从 localStorage 读最高分，就会出现
// 「首页显示 320 分、排行榜有 320 分、游戏页显示 0 分」——
// 用户会以为成绩丢了。这条直接命中「排行榜是我的核心诉求」。

test("贪吃蛇页的最高分从数据库读（不是 localStorage）", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi({ stats: { game: "snake", best: 320, plays: 3, avg: 100, rank: 1 } })
  page.api = api
  page.onMount()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(page.state.best, 320,
    "最高分应来自数据库，实际：" + page.state.best)
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("最高 320 分") >= 0,
    "页面应显示数据库里的最高分：" + text.slice(0, 120))
})

test("2048 页的最高分从数据库读（不是 localStorage）", async function () {
  const page = createPage("pages/game2048")
  const api = fakeApi({ stats: { game: "game2048", best: 4096, plays: 2, avg: 100, rank: 1 } })
  page.api = api
  page.onMount()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(page.state.best, 4096,
    "最高分应来自数据库，实际：" + page.state.best)
})

test("数据库读不到最高分时退回本地兜底值（不显示 0 也不报错）", async function () {
  const gameStorage = require("../../shared/games/storage.js")
  const page = createPage("pages/snake")
  const api = fakeApi()
  api.getStats = function () { return Promise.reject(new Error("接口挂了")) }
  page.api = api
  // 本地有个老值（没迁移走的用户）
  gameStorage.updateSnakeBestScore(88)
  page.onMount()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(page.state.best, 88,
    "接口失败应退回本地兜底值，实际：" + page.state.best)
})

test("数据库没有该游戏时最高分为 0，不该崩", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi({ stats: { game: "snake", best: 0, plays: 0, avg: 0, rank: 1 } })
  page.api = api
  page.onMount()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(page.state.best, 0)
})

test("结算后刷新最高分（写完这局重新读数据库）", async function () {
  const page = createPage("pages/snake")
  const api = fakeApi({ stats: { game: "snake", best: 320, plays: 3, avg: 100, rank: 1 } })
  page.api = api
  page.onMount()
  await new Promise(function (r) { setTimeout(r, 0) })
  page.onStart()
  page.__game.score = 500
  page.onGameOver()
  await new Promise(function (r) { setTimeout(r, 0) })
  await new Promise(function (r) { setTimeout(r, 0) })
  // 结算后应重新拉一次统计，页面 best = 数据库里的最高分
  assert.strictEqual(page.state.best, 320,
    "结算后最高分应刷新成数据库的值，实际：" + page.state.best)
})
