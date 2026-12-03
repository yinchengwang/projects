"use strict"
/**
 * games-score-penalty.test.js —— 贪吃蛇「用时惩罚只扣一次」
 *
 * 背景（真实缺陷）：
 *   功能类化之后，贪吃蛇有两套引擎：
 *     · 功能类 core（shared/features/games/snake/core.js）—— tick() 里按 timeCap
 *       扣了超时分，vm.score 是**扣完**的分；
 *     · 页面 legacy 引擎（shared/games/snake.js）—— 自己不扣，靠 saveResult()
 *       调 computeScore({timeCap}) 扣。
 *   页面 saveResult() 不区分来源，导致功能类路径下「core 扣一次 + computeScore 又扣一次」，
 *   超时 3 秒入库就少 6 分。这组用例把「只扣一次」钉住。
 *
 * 强度说明：
 *   - 前半段是行为断言：用真实 snake core + 真实 scoring.js 算出真实分数，
 *     断言最终入库分 = core 扣完的分（不是再扣一次的 94）。
 *   - 后半段是接线断言：真的按页面 onMount → 功能类 → 撞墙 over 的路径跑一遍，
 *     断言 onChanged 传给 saveResult 的 opts.skipTimePenalty === true
 *     （防止有人只改 saveResult 忘了改调用点，或反之）。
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

const snakeEngine = require("../../shared/games/snake.js")
const { getAdapter } = require("../../shared/games/engine-adapter.js")
const { computeScore } = require("../../shared/games/scoring.js")
const createSnakeCore = require("../../shared/features/games/snake/core.js").create

/** 页面里的用时上限：5 分钟 */
const TIME_CAP = 5 * 60 * 1000
/** 超时 3 秒 → 应扣 3 分 */
const OVERTIME_MS = 3 * 1000
const DURATION_MS = TIME_CAP + OVERTIME_MS

/**
 * 带初始分的真实贪吃蛇引擎。
 *
 * 只是为了造出「有分可扣」的局面：create + tick + adapter 全是真实实现，
 * 仅把 createInitialState 返回的 state.score 预置成指定值。
 *
 * 食物固定到左上角（0,0）：初始蛇头在中场朝右，第一帧不会吃到它。
 * 不固定的话食物可能随机长在蛇头正前方，tick 一下 +10 分，
 * 断言就变成时好时坏的 flaky。
 * @param {number} seedScore
 * @returns {object} 引擎
 */
function engineWithScore (seedScore) {
  return {
    createInitialState: function () {
      const s = snakeEngine.createInitialState()
      s.score = seedScore
      s.food = { x: 0, y: 0 }
      return s
    },
    setDirection: snakeEngine.setDirection,
    tick: snakeEngine.tick,
    getGrid: snakeEngine.getGrid,
    Direction: snakeEngine.Direction,
    SNAKE_CONFIG: snakeEngine.SNAKE_CONFIG
  }
}

test.beforeEach(function () {
  stub.reset()
  // achievements.setApi 写的是模块级单例，reset() 清不掉，会漏进下一条用例
  require("../../shared/games/achievements.js").setApi(null)
})

// ==================== 真实 core 的扣分行为 ====================

test("真实 snake core 已经在 tick 里按 timeCap 扣过超时分", function () {
  const core = createSnakeCore({
    engine: engineWithScore(100),
    adapter: getAdapter("snake"),
    timeCap: TIME_CAP
  })
  core.start()
  const startedAt = core.state.startedAt
  // 注入时间戳：超时 3 秒
  const vm = core.tick(startedAt + DURATION_MS)
  assert.strictEqual(vm.score, 97, "core 应扣掉 3 分（100 → 97），实际 " + vm.score)
})

test("core 扣完的分数入库时只扣一次（不是 94）", function () {
  const core = createSnakeCore({
    engine: engineWithScore(100),
    adapter: getAdapter("snake"),
    timeCap: TIME_CAP
  })
  core.start()
  const startedAt = core.state.startedAt
  const vm = core.tick(startedAt + DURATION_MS)
  assert.strictEqual(vm.score, 97)

  // 功能类路径：score 已是 core 扣完的分，skipTimePenalty 让 computeScore 不再扣
  const onlyOnce = computeScore({ base: vm.score, durationMs: DURATION_MS, timeCap: 0 })
  assert.strictEqual(onlyOnce, 97, "功能类路径入库应是 97（只扣一次）")

  // 反证：不走 skipTimePenalty 会扣第二遍 —— 这正是修复前的缺陷
  const twice = computeScore({ base: vm.score, durationMs: DURATION_MS, timeCap: TIME_CAP })
  assert.strictEqual(twice, 94, "少了 skipTimePenalty 就会扣两遍（97 → 94）")
  assert.notStrictEqual(onlyOnce, twice, "修复后两条路径必须给出不同的分")
})

// ==================== 页面 saveResult 的两条路径 ====================

/** 加载页面模块并取回页面配置 */
function loadSnakePage () {
  const abs = path.resolve(__dirname, "..", "..", "client", "games", "pages", "snake.js")
  let config = null
  global.__GAMES_PAGE__ = function (o) { config = o }
  try {
    delete require.cache[require.resolve(abs)]
    require(abs)
  } finally {
    delete global.__GAMES_PAGE__
  }
  if (!config) throw new Error("snake 页面未调用 __GAMES_PAGE__()")
  return config
}

/** 造一个记录写库 payload 的假 api */
function fakeApi () {
  const calls = []
  const api = {
    calls: calls,
    saveScore: function (rec) {
      calls.push(rec)
      return Promise.resolve({ id: 1, rank: 1, isBest: false, score: rec.score })
    },
    getStats: function () { return Promise.resolve({ game: "snake", best: 0, plays: 0, avg: 0, rank: 1 }) },
    getOverview: function () { return Promise.resolve({}) },
    getAchievements: function () { return Promise.resolve([]) },
    unlockAchievement: function () { return Promise.resolve(true) }
  }
  return api
}

/** 构造页面实例（与 games-save-result.test.js 同法） */
function createPage () {
  const config = loadSnakePage()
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

test("功能类路径：saveResult(..., {skipTimePenalty:true}) 不再扣用时", async function () {
  const page = createPage()
  const api = fakeApi()
  page.api = api
  // 直接喂 core 扣完的 97 分
  page.saveResult(97, DURATION_MS, { skipTimePenalty: true })
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(api.calls[0].score, 97,
    "功能类路径不该再扣一次，实际入库 " + api.calls[0].score)
})

test("legacy 路径：saveResult 不带 opts 时仍按 computeScore 扣用时（行为不变）", async function () {
  const page = createPage()
  const api = fakeApi()
  page.api = api
  // legacy 引擎不扣时间，页面自己拿满分 100 交给 computeScore
  page.saveResult(100, DURATION_MS)
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(api.calls.length, 1)
  assert.strictEqual(api.calls[0].score, 97,
    "legacy 路径应扣 3 分（100 → 97），实际 " + api.calls[0].score)
})

test("两条路径对同一局给出同一个分（不存在谁多扣谁少扣）", async function () {
  const legacyPage = createPage()
  const legacyApi = fakeApi()
  legacyPage.api = legacyApi
  legacyPage.saveResult(100, DURATION_MS)

  const core = createSnakeCore({
    engine: engineWithScore(100),
    adapter: getAdapter("snake"),
    timeCap: TIME_CAP
  })
  core.start()
  const vm = core.tick(core.state.startedAt + DURATION_MS)

  const featurePage = createPage()
  const featureApi = fakeApi()
  featurePage.api = featureApi
  featurePage.saveResult(vm.score, DURATION_MS, { skipTimePenalty: true })

  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(featureApi.calls[0].score, legacyApi.calls[0].score,
    "legacy 与功能类同一局应入库同分：功能类 " + featureApi.calls[0].score +
    " / legacy " + legacyApi.calls[0].score)
  assert.strictEqual(featureApi.calls[0].score, 97)
})

// ==================== 接线：onChanged 真的传了 skipTimePenalty ====================

test("功能类撞墙结算时，onChanged 调用 saveResult 会带上 skipTimePenalty", function () {
  const page = createPage()
  const api = fakeApi()
  page.api = api

  // 给页面一个能取到功能类容器的根节点（dom-stub 节点够用）
  const box = global.document.createElement("div")
  const root = { querySelector: function (sel) { return sel === "#gm-feature-root" ? box : null } }

  page.onMount(root)
  try {
    assert.strictEqual(page.features.length, 1, "功能类应挂上一个实例")
    const handle = page.features[0]

    const seen = []
    page.saveResult = function (score, durationMs, opts) {
      seen.push({ score: score, durationMs: durationMs, opts: opts })
      return Promise.resolve({})
    }

    // 让 core 处于「进行中且已远超时」：一直往右撞墙，10 步内 over
    handle.core.state.status = "playing"
    handle.core.state.startedAt = Date.now() - DURATION_MS
    for (let i = 0; i < 40 && handle.core.view().status !== "over"; i++) handle.step()

    assert.strictEqual(handle.core.view().status, "over", "应已撞墙结束")
    assert.strictEqual(seen.length, 1, "一局只结算一次，实际 " + seen.length)
    assert.ok(seen[0].opts && seen[0].opts.skipTimePenalty === true,
      "onChanged 必须传 {skipTimePenalty:true}，否则入库分会被扣两遍")
  } finally {
    page.onUnmount()
  }
})
