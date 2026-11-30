"use strict"
/**
 * games-view.test.js —— games 视图层
 *
 * 只断言「5 个页面能加载、能渲染、路由表齐」，引擎规则由 games-engine.test.js 覆盖。
 */

const test = require("node:test")
const assert = require("node:assert")
const path = require("node:path")

const dom = require("./dom-stub.js")
dom.install()

// Node 下没有 localStorage，复用 wb-stub 的内存版替身
const stub = require("./wb-stub.js")
stub.installLocalStorage()

// Node 下没有 history，platform.navigateTo 会用到
if (typeof global.history === "undefined") {
  global.history = {
    pushState: function () {},
    replaceState: function () {},
    back: function () {}
  }
}

const gameStorage = require("../../shared/games/storage.js")

const PAGES = [
  "pages/index",
  "pages/snake",
  "pages/game2048",
  "pages/sudoku",
  "pages/match3",
  "pages/leaderboard",
  "pages/history"
]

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

/** 构造可直接调用的页面实例（与浏览器入口一致：补 setData） */
function createPage (route) {
  const config = loadPage(route)
  const inst = {}
  Object.keys(config).forEach(function (key) { inst[key] = config[key] })
  inst.data = JSON.parse(JSON.stringify(config.data || {}))
  inst.state = Object.assign({}, inst.data)
  // 与小程序一致：setData 同时更新 data 与 state（页面里两种读法都有）
  inst.setData = function (patch) {
    Object.keys(patch || {}).forEach(function (key) {
      inst.data[key] = patch[key]
      inst.state[key] = patch[key]
    })
  }
  return inst
}

/**
 * 递归收集指定 class 的节点的文本。
 *
 * 比在整页 textContent 里找子串准 —— 分数「200」里也有数字 2，
 * 只有点名次节点才能断言「第 2 名」到底在不在。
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

/**
 * 拦住 platform.showToast，记录弹出的提示标题。
 *
 * 平台层的 toast 宿主是模块级变量（缓存住 body 里的那个节点），
 * 直接读 DOM 会串到别的用例上 —— 所以这里换成桩，
 * 记录调用内容，断言「弹了哪些提示」。
 *
 * @returns {Array<string>} 已记录到的标题（按弹出顺序）
 */
function toasts () {
  if (!toasts.list) toasts.list = []
  return toasts.list
}

/** 替换 platform.showToast 为记录用的桩 */
function installToastRecorder () {
  const platform = require("../../shared/platform.js")
  if (!platform.__origShowToast) platform.__origShowToast = platform.showToast
  platform.showToast = function (opts) {
    toasts().push(String((opts && opts.title) || ""))
    return null
  }
}

/** 还原 platform.showToast */
function restoreToast () {
  const platform = require("../../shared/platform.js")
  if (platform.__origShowToast) platform.showToast = platform.__origShowToast
}

test.beforeEach(function () {
  stub.reset()
  toasts().length = 0
  installToastRecorder()
})

test.afterEach(function () {
  restoreToast()
})

test("7 个页面模块都能加载且形状正确", function () {
  PAGES.forEach(function (route) {
    const page = loadPage(route)
    assert.strictEqual(typeof page.render, "function", route + " 应有 render()")
    assert.ok(page.data && typeof page.data === "object", route + " 应有 data")
  })
})

test("每个页面的 render() 都产出节点且不抛异常", function () {
  PAGES.forEach(function (route) {
    const page = loadPage(route)
    page.state = Object.assign({}, page.data)
    const node = page.render(page.state)
    assert.ok(node, route + " 的 render 应返回节点")
  })
})

test("渲染结果不含 undefined / NaN", function () {
  PAGES.forEach(function (route) {
    const page = loadPage(route)
    page.state = Object.assign({}, page.data)
    const text = page.render(page.state).textContent
    assert.ok(text.indexOf("undefined") < 0, route + " 含 undefined：" + text.slice(0, 120))
    assert.ok(text.indexOf("NaN") < 0, route + " 含 NaN：" + text.slice(0, 120))
  })
})

test("路由表覆盖 7 个页面", function () {
  const { ROUTES } = require("../../client/games/router.js")
  assert.strictEqual(Object.keys(ROUTES).length, 7)
  assert.ok(ROUTES["/pages/leaderboard"], "应有排行榜页路由")
  assert.ok(ROUTES["/pages/history"], "应有历史记录页路由")
})

/**
 * 造一个假的 api（首页汇总改走接口后，onMount 不再同步出数据）。
 *
 * @param {object} [opts]
 * @returns {object}
 */
function fakeApi (opts) {
  const o = opts || {}
  const overview = o.overview || {
    snake: { best: 120, plays: 3, avg: 80 },
    game2048: { best: 0, plays: 0, avg: 0 },
    sudoku: { best: 0, plays: 0, avg: 0 },
    match3: { best: 0, plays: 0, avg: 0 }
  }
  const calls = o.calls || []
  return {
    calls: calls,
    getOverview: function () { return Promise.resolve(overview) },
    getAchievements: function () { return Promise.resolve(o.achievements || []) },
    getMeta: function () { return Promise.resolve(null) },
    setMeta: function () { return Promise.resolve(true) },
    saveScore: function () { return Promise.resolve({ id: 1, rank: 1, isBest: true, score: 0 }) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) },
    // 「清空全部进度」要同时清数据库 —— 首页读的是数据库，
    // 只清本地的话清完首页还显示旧最高分与旧局数
    clearAll: function (game) {
      calls.push({ clearAll: game })
      return Promise.resolve({ scores: 1, progress: 0, achievements: 0 })
    }
  }
}

test("首页挂载后列出 4 个游戏与最高分", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi()
  await page.onMount()
  assert.strictEqual(page.state.entries.length, 4)
  assert.strictEqual(page.state.achievementTotal, 8)
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("贪吃蛇") >= 0, "应列出贪吃蛇")
  assert.ok(text.indexOf("最高 120 分") >= 0, "应显示贪吃蛇最高分")
})

test("首页成就墙可展开收起", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi()
  await page.onMount()
  page.onToggleAchievements()
  assert.strictEqual(page.state.showAchievements, true)
  assert.strictEqual(page.state.achievements.length, 8)
  page.onToggleAchievements()
  assert.strictEqual(page.state.showAchievements, false)
})

test("首页清空进度后最高分归零", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi()
  await page.onMount()
  // onMount 里的迁移会把老键清掉，所以分数要在挂载之后再写
  gameStorage.updateSnakeBestScore(200)

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(true, "")
  await pending

  assert.strictEqual(gameStorage.getSnakeBestScore(), 0)
})

test("清空进度同时清数据库（否则首页还显示旧最高分，两边永久不一致）", async function () {
  gameStorage.updateSnakeBestScore(200)
  const calls = []
  const page = createPage("pages/index")
  page.api = fakeApi({ calls: calls })
  await page.onMount()

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(true, "")
  await pending

  assert.strictEqual(calls.length, 1, "应调一次 clearAll 清数据库")
  assert.strictEqual(calls[0].clearAll, undefined, "不传 game 就是清全部")
})

test("取消清空时不清数据库也不清本地", async function () {
  const calls = []
  const page = createPage("pages/index")
  page.api = fakeApi({ calls: calls })
  await page.onMount()
  // onMount 里的迁移会把老键清掉，所以分数要在挂载之后再写
  gameStorage.updateSnakeBestScore(200)

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(false, "")
  await pending

  assert.strictEqual(calls.length, 0, "取消就不该动数据库")
  assert.strictEqual(gameStorage.getSnakeBestScore(), 200, "取消就不该动本地")
})

test("取消清空时不弹「已清空」提示（什么都没删就别报成功）", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi()
  await page.onMount()
  gameStorage.updateSnakeBestScore(200)

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(false, "")
  await pending

  const titles = toasts()
  assert.ok(titles.indexOf("已清空") < 0,
    "取消清空不该弹「已清空」，实际弹了：" + JSON.stringify(titles))
})

test("确认清空后弹「已清空」提示", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi()
  await page.onMount()

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(true, "")
  await pending

  const titles = toasts()
  assert.ok(titles.indexOf("已清空") >= 0,
    "确认清空应弹「已清空」，实际弹了：" + JSON.stringify(titles))
})

test("清库失败时不清本地、不弹「已清空」（数据库没清就别报成功）", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi()
  // 把 clearAll 换成会失败的版本 —— 数据库清不掉
  page.api.clearAll = function () {
    return Promise.reject(new Error("数据库连接失败"))
  }
  await page.onMount()
  // onMount 里的迁移会把老键清掉，所以分数要在挂载之后再写
  gameStorage.updateSnakeBestScore(200)

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(true, "")
  await pending

  // 数据库没清 → 本地也不该清（两边都没动，仍然一致）
  assert.strictEqual(gameStorage.getSnakeBestScore(), 200,
    "清库失败时本地不该被清掉")
  const titles = toasts()
  assert.ok(titles.indexOf("已清空") < 0,
    "清库失败不该弹「已清空」，实际弹了：" + JSON.stringify(titles))
  assert.ok(titles.some(function (t) { return t.indexOf("清空失败") >= 0 }),
    "清库失败应弹错误提示，实际弹了：" + JSON.stringify(titles))
})

test("清库能力缺失时不清本地、不弹「已清空」（接口不存在也算失败）", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi()
  // 把 clearAll 整个删掉 —— 这个接口不存在，
  // 清库这一步根本没发生，数据库里的成绩一条没删
  delete page.api.clearAll
  await page.onMount()
  // onMount 里的迁移会把老键清掉，所以分数要在挂载之后再写
  gameStorage.updateSnakeBestScore(200)

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(true, "")
  await pending

  // 数据库没清 → 本地也不该清（两边都没动，仍然一致）
  assert.strictEqual(gameStorage.getSnakeBestScore(), 200,
    "没有 clearAll 能力时本地不该被清掉")
  const titles = toasts()
  assert.ok(titles.indexOf("已清空") < 0,
    "没有 clearAll 能力不该弹「已清空」，实际弹了：" + JSON.stringify(titles))
  assert.ok(titles.some(function (t) { return t.indexOf("清空失败") >= 0 }),
    "没有 clearAll 能力应弹错误提示，实际弹了：" + JSON.stringify(titles))
})

test("清库失败时成就墙不被收起（数据库没清就别塌成就墙）", async function () {
  const page = createPage("pages/index")
  page.api = fakeApi({ achievements: [{ id: "snake_first_blood" }] })
  page.api.clearAll = function () {
    return Promise.reject(new Error("数据库连接失败"))
  }
  await page.onMount()
  // 先展开成就墙 —— 清库失败时它不该被收起
  page.onToggleAchievements()
  assert.strictEqual(page.state.showAchievements, true)
  assert.strictEqual(page.state.achievements.length, 8)

  const platform = require("../../shared/platform.js")
  const pending = page.onClear()
  platform.__testClickModal(true, "")
  await pending

  // 清库失败 → 数据库里的成绩一条没删 → 成就墙不该被收起
  assert.strictEqual(page.state.showAchievements, true,
    "清库失败时成就墙不该被收起")
  assert.strictEqual(page.state.achievements.length, 8,
    "清库失败时成就墙不该被清空")
})

test("成就数与成就墙用同一个数据源（数据库的解锁名单）", async function () {
  const page = createPage("pages/index")
  // 数据库里有 2 个成就解锁了
  page.api = fakeApi({
    achievements: [{ id: "snake_first_blood" }, { id: "snake_score_100" }]
  })
  await page.onMount()
  // 折叠处显示的数字 = 数据库里的条数
  assert.strictEqual(page.state.unlockedCount, 2)
  page.onToggleAchievements()
  // 展开后点亮的也应该是这 2 个（不是本地那份）
  const unlocked = page.state.achievements.filter(function (a) { return a.unlocked })
  assert.strictEqual(unlocked.length, 2, "点亮的成就数应与折叠处一致")
  assert.strictEqual(page.state.achievements.length, 8, "墙上还是 8 项")
})

test("首页的汇总与成就是并行发的（不是串行，多一个 RTT）", async function () {
  const page = createPage("pages/index")
  // 两个接口各自挂住，直到两者都发起过才一起放行 ——
  // 串行的话第二个接口永远不会发起，测试会超时
  let overviewAsked = false
  let achAsked = false
  let release = null
  const gate = new Promise(function (resolve) { release = resolve })
  page.api = {
    getOverview: function () {
      overviewAsked = true
      return gate.then(function () {
        return { snake: { best: 1, plays: 1, avg: 1 } }
      })
    },
    getAchievements: function () {
      achAsked = true
      return gate.then(function () { return [] })
    },
    getMeta: function () { return Promise.resolve(null) },
    setMeta: function () { return Promise.resolve(true) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) },
    clearAll: function () { return Promise.resolve({}) }
  }
  const pending = page.onMount()
  // 等两个接口都被发起
  await new Promise(function (r) { setTimeout(r, 20) })
  assert.ok(overviewAsked, "应发起汇总接口")
  assert.ok(achAsked, "应发起成就接口 —— 串行的话它还没轮到")
  release()
  await pending
})

test("成就接口失败只降级成就，成绩汇总照常显示", async function () {
  const page = createPage("pages/index")
  page.api = {
    getOverview: function () {
      return Promise.resolve({ snake: { best: 120, plays: 3, avg: 80 } })
    },
    // 成就接口挂了 —— 首页主功能（成绩汇总）不该被它拖下水
    getAchievements: function () { return Promise.reject(new Error("成就接口挂了")) },
    getMeta: function () { return Promise.resolve(null) },
    setMeta: function () { return Promise.resolve(true) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) },
    clearAll: function () { return Promise.resolve({}) }
  }
  await page.onMount()
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("最高 120 分") >= 0,
    "成就挂了不该影响成绩汇总：" + text.slice(0, 200))
  assert.ok(text.indexOf("读不到成绩") < 0,
    "成绩读得到就不该显示「读不到成绩」：" + text.slice(0, 200))
  assert.strictEqual(page.state.unlockedCount, 0, "成就降级后解锁数是 0")
})

test("成绩接口失败时首页显示「读不到成绩」，成就照常统计", async function () {
  const page = createPage("pages/index")
  page.api = {
    getOverview: function () { return Promise.reject(new Error("汇总接口挂了")) },
    getAchievements: function () { return Promise.resolve([{ id: "snake_first_blood" }]) },
    getMeta: function () { return Promise.resolve(null) },
    setMeta: function () { return Promise.resolve(true) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) },
    clearAll: function () { return Promise.resolve({}) }
  }
  await page.onMount()
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("读不到成绩") >= 0,
    "汇总失败应显示「读不到成绩」：" + text.slice(0, 200))
  assert.strictEqual(page.state.unlockedCount, 1, "汇总挂了不该影响成就数")
})

test("贪吃蛇开始后状态变成 playing，方向键能改引擎方向", function () {
  const page = createPage("pages/snake")
  page.onMount()
  page.onStart()
  assert.strictEqual(page.state.status, "playing")
  page.onDirection("up")
  assert.strictEqual(page.__game.nextDirection, require("../../shared/games/snake.js").Direction.UP)
  page.onPause()
  assert.strictEqual(page.state.status, "paused")
  page.onUnmount()
})

test("贪吃蛇开局蛇身 3 节", function () {
  const page = createPage("pages/snake")
  page.onMount()
  assert.strictEqual(page.__game.snake.length, 3)
  page.onUnmount()
})

test("2048 开始后能移动并计分", function () {
  const page = createPage("pages/game2048")
  page.onMount()
  page.onStart()
  assert.strictEqual(page.state.status, "playing")
  // 手工构造一个必定能合并的棋盘
  page.__game.board = [
    [2, 2, 0, 0],
    [0, 0, 0, 0],
    [0, 0, 0, 0],
    [0, 0, 0, 0]
  ]
  page.__game.score = 0
  page.doMove("left")
  assert.strictEqual(page.__game.score, 4, "2+2 应得 4 分")
  page.onUnmount()
})

test("数独能开始第 1 关并填入数字", function () {
  const page = createPage("pages/sudoku")
  page.onMount()
  const first = page.state.chapters[0]
  page.onLevelTap(first.id, 1, true)
  assert.strictEqual(page.state.phase, "play")
  assert.strictEqual(page.state.currentLevel, 1)
  assert.strictEqual(page.state.cells.length, 81)
  page.onUnmount()
})

test("数独未解锁章节时提示且不进入对局", function () {
  const page = createPage("pages/sudoku")
  page.onMount()
  const chapter2 = page.state.chapters.filter(function (c) { return c.id === 2 })[0]
  page.onLevelTap(chapter2.id, 1, true)
  assert.strictEqual(page.state.phase, "menu", "未解锁章节不应进入对局")
  page.onUnmount()
})

test("消消乐能开始第 1 关并渲染 81 格", function () {
  const page = createPage("pages/match3")
  page.onMount()
  page.startLevel(1)
  assert.strictEqual(page.state.phase, "play")
  assert.strictEqual(page.state.level, 1)
  assert.strictEqual(page.state.cells.length, 81)
  assert.ok(page.state.goals.length >= 1, "应至少有一个目标")
  page.onUnmount()
})

test("消消乐章节列表 6 章，第 1 章默认解锁", function () {
  const page = createPage("pages/match3")
  page.onMount()
  assert.strictEqual(page.state.chapters.length, 6)
  assert.strictEqual(page.state.chapters[0].unlocked, true)
  page.onUnmount()
})

test("2048 结束后不再显示「结束本局」按钮", function () {
  // 结算已经写过一次成绩了，继续显示这个按钮只会让人以为还能再结算一次。
  const page = createPage("pages/game2048")
  page.onMount()
  page.onStart()
  page.__game.hasWon = true
  page.__game.keepGoing = false
  page.state.hasWon = true
  page.state.keepGoing = false
  page.state.status = "playing"
  const before = page.render(page.state).textContent
  assert.ok(before.indexOf("结束本局") >= 0, "进行中应显示「结束本局」：" + before.slice(0, 150))

  page.state.status = "over"
  const after = page.render(page.state).textContent
  assert.ok(after.indexOf("结束本局") < 0,
    "结束后不该再显示「结束本局」：" + after.slice(0, 150))
  page.onUnmount()
})

test("贪吃蛇页的最高分取自数据库（迁移后 localStorage 已无此键）", async function () {
  // 迁移把老键删了（数据进了数据库），只读 localStorage 会显示 0 分，
  // 用户会以为成绩丢了 —— 首页/排行榜有 320 分，游戏页却显示 0。
  const page = createPage("pages/snake")
  page.api = {
    getStats: function (game) {
      return Promise.resolve({ game: game, best: 320, plays: 3, avg: 100, rank: 1 })
    },
    getOverview: function () { return Promise.resolve({}) },
    getAchievements: function () { return Promise.resolve([]) },
    getMeta: function () { return Promise.resolve(null) },
    setMeta: function () { return Promise.resolve(true) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) }
  }
  page.onMount()
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.strictEqual(page.state.best, 320,
    "最高分应来自数据库，实际：" + page.state.best)
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("最高 320 分") >= 0,
    "页面应显示数据库里的最高分：" + text.slice(0, 150))
  page.onUnmount()
})

test("排行榜页渲染出分数、时间与关卡", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [{ id: 1, game: "match3", score: 300, playedAt: new Date(2026, 0, 5, 9, 8).getTime(), level: 3 }],
    stats: { best: 300, plays: 5, avg: 120, rank: 1 }
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("300") >= 0, "应显示分数：" + text.slice(0, 200))
  assert.ok(text.indexOf("1-05 09:08") >= 0, "应显示格式化时间：" + text.slice(0, 200))
  assert.ok(text.indexOf("第 3 关") >= 0, "三消应显示关卡号：" + text.slice(0, 200))
  assert.ok(text.indexOf("第 1 名") >= 0, "应显示我的名次：" + text.slice(0, 200))
})

test("排行榜页的 level 文案按游戏区分，不出现无意义的「等级 1」", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [
      { id: 1, game: "snake", score: 300, level: 1 },
      { id: 2, game: "game2048", score: 200, level: 1 },
      // 数独用 level 2（困难）—— level 1 是新旧语义含义相反的歧义值，不显示
      { id: 3, game: "sudoku", score: 100, level: 2 },
      { id: 4, game: "match3", score: 50, level: 3 }
    ]
  })
  const text = page.render(page.state).textContent
  // 贪吃蛇 / 2048 的 level 恒为 1，是噪音，整句不显示
  assert.ok(text.indexOf("等级") < 0, "不应出现「等级」字样：" + text.slice(0, 200))
  // 数独的 level 是难度索引 → 显示难度名，不显示倍率
  assert.ok(text.indexOf("难度 困难") >= 0, "数独应显示难度名：" + text.slice(0, 200))
  assert.ok(text.indexOf("等级 1") < 0, "数独不该显示「等级 1」：" + text.slice(0, 200))
  assert.ok(text.indexOf("1.5") < 0, "难度倍率不该出现在榜上：" + text.slice(0, 200))
  // 三消显示关卡号
  assert.ok(text.indexOf("第 3 关") >= 0, "三消应显示关卡号：" + text.slice(0, 200))
})

test("排行榜页数独难度索引越界时不硬编一个名字", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [{ id: 1, game: "sudoku", score: 100, level: 7 }]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("难度") < 0, "越界难度不该硬编名字：" + text.slice(0, 200))
  assert.ok(text.indexOf("undefined") < 0, "不该出现 undefined：" + text.slice(0, 200))
})

test("数独 level = 1 是歧义值，不显示难度（宁可少显示也不要显示错）", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    // 老记录（系数语义）：level 1 = 简单系数
    scores: [{ id: 1, game: "sudoku", score: 100, level: 1 }]
  })
  const text = page.render(page.state).textContent
  // 新语义下 1 是「中等」，旧语义下 1 是「简单」—— 无法区分，一律不显示
  assert.ok(text.indexOf("难度") < 0, "歧义值不该显示难度文案：" + text.slice(0, 200))
  assert.ok(text.indexOf("中等") < 0, "老简单局不该显示成「难度 中等」：" + text.slice(0, 200))
  assert.ok(text.indexOf("undefined") < 0, "不该出现 undefined：" + text.slice(0, 200))
})

test("数独老数据（难度系数语义）不显示难度文案", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [
      { id: 1, game: "sudoku", score: 100, level: 1 },   // 老：简单系数
      { id: 2, game: "sudoku", score: 150, level: 1.5 }, // 老：中等系数
      { id: 3, game: "sudoku", score: 200, level: 2 }     // 老：困难系数（含义一致，可显示）
    ]
  })
  const text = page.render(page.state).textContent
  // 1 与 1.5 都无法可靠解读 → 不显示
  assert.ok(text.indexOf("难度 中等") < 0, "歧义值不该显示「难度 中等」：" + text.slice(0, 200))
  assert.ok(text.indexOf("难度 简单") < 0, "不该显示「难度 简单」：" + text.slice(0, 200))
  // 2 在新旧两种语义下都是困难 → 可以显示
  assert.ok(text.indexOf("难度 困难") >= 0, "level 2 应显示「难度 困难」：" + text.slice(0, 200))
})

test("数独新数据（难度索引语义）显示对应的难度名", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [
      { id: 1, game: "sudoku", score: 100, level: 0 }, // 新：简单
      { id: 2, game: "sudoku", score: 150, level: 1 }, // 新：中等（歧义值 → 不显示）
      { id: 3, game: "sudoku", score: 200, level: 2 }  // 新：困难
    ]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("难度 简单") >= 0, "level 0 应显示「难度 简单」：" + text.slice(0, 200))
  assert.ok(text.indexOf("难度 困难") >= 0, "level 2 应显示「难度 困难」：" + text.slice(0, 200))
  // level 1 是歧义值 —— 新语义是「中等」，老语义是「简单」，无法区分 → 不显示
  assert.ok(text.indexOf("难度 中等") < 0, "歧义值不该显示「难度 中等」：" + text.slice(0, 200))
})

test("排行榜页并列分数显示并列名次 1、1、3", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [
      { id: 1, score: 300 },
      { id: 2, score: 300 },
      { id: 3, score: 200 }
    ]
  })
  const node = page.render(page.state)
  // 同分同号，下一档跳号：1、1、3（不是 1、2、3）
  assert.deepStrictEqual(textsOfClass(node, "game-rank-no"), ["1", "1", "3"])
})

test("排行榜页标出未通关的局（分数照写，靠 detail.won 区分）", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [
      { id: 1, game: "match3", score: 3000, level: 5, detail: { won: true, stars: 3 } },
      { id: 2, game: "match3", score: 2000, level: 5, detail: { won: false } }
    ]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("3000") >= 0, "应显示分数：" + text.slice(0, 200))
  assert.ok(text.indexOf("未通关") >= 0, "失败局应标出「未通关」：" + text.slice(0, 200))
  assert.ok(text.indexOf("3 星") >= 0, "通关局应显示星级：" + text.slice(0, 200))
})

test("排行榜页名次按分数严格高于自己计数", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, {
    scores: [
      { id: 1, score: 400 },
      { id: 2, score: 350 },
      { id: 3, score: 300 },
      { id: 4, score: 300 },
      { id: 5, score: 300 }
    ]
  })
  const node = page.render(page.state)
  // 300 分三行并列第 3 名
  assert.deepStrictEqual(textsOfClass(node, "game-rank-no"), ["1", "2", "3", "3", "3"])
})

test("排行榜页空态时给出提示", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, { scores: [], stats: {} })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("还没有成绩") >= 0, "应有空态提示：" + text.slice(0, 200))
})

test("排行榜页读表中显示加载提示", function () {
  const page = loadPage("pages/leaderboard")
  page.state = Object.assign({}, page.data, { scores: [], stats: {}, loading: true })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("读表中") >= 0, "应有加载提示：" + text.slice(0, 200))
})

test("历史页渲染出时间、中文游戏名、分数与用时", function () {
  const page = loadPage("pages/history")
  page.state = Object.assign({}, page.data, {
    history: [{
      id: 1,
      game: "game2048",
      score: 50,
      playedAt: new Date(2026, 0, 5, 9, 8).getTime(),
      durationMs: 65000
    }]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("1-05 09:08") >= 0, "应显示格式化时间：" + text.slice(0, 200))
  assert.ok(text.indexOf("2048") >= 0, "应显示中文游戏名而非原始 key：" + text.slice(0, 200))
  assert.ok(text.indexOf("game2048") < 0, "不应出现原始 key：" + text.slice(0, 200))
  assert.ok(text.indexOf("50") >= 0, "应显示分数：" + text.slice(0, 200))
  assert.ok(text.indexOf("用时 1:05") >= 0, "应显示用时：" + text.slice(0, 200))
})

test("历史页用时超过一小时走 时:分:秒 分支", function () {
  const page = loadPage("pages/history")
  page.state = Object.assign({}, page.data, {
    history: [{ id: 1, game: "snake", score: 10, playedAt: 1, durationMs: 3725000 }]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("用时 1:02:05") >= 0, "应显示 时:分:秒：" + text.slice(0, 200))
})

test("历史页缺 playedAt 时不出现 NaN", function () {
  const page = loadPage("pages/history")
  page.state = Object.assign({}, page.data, {
    history: [{ id: 1, game: "snake", score: 10, playedAt: undefined, durationMs: 1000 }]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("NaN") < 0, "缺 playedAt 不应出现 NaN：" + text.slice(0, 200))
})

test("历史页标出未通关的局与通关星级（与排行榜页同一套口径）", function () {
  const page = loadPage("pages/history")
  page.state = Object.assign({}, page.data, {
    history: [
      { id: 1, game: "match3", score: 3000, playedAt: 1, durationMs: 1000, detail: { won: true, stars: 3 } },
      { id: 2, game: "match3", score: 2000, playedAt: 1, durationMs: 1000, detail: { won: false } }
    ]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("未通关") >= 0, "失败局应标出「未通关」：" + text.slice(0, 200))
  assert.ok(text.indexOf("3 星") >= 0, "通关局应显示星级：" + text.slice(0, 200))
})

test("历史页的关卡 / 通关文案顺序与排行榜页一致（关卡在前、通关在后）", function () {
  const historyPage = loadPage("pages/history")
  historyPage.state = Object.assign({}, historyPage.data, {
    history: [
      { id: 1, game: "match3", score: 2000, playedAt: 1, durationMs: 1000, level: 3, detail: { won: false } },
      { id: 2, game: "match3", score: 3000, playedAt: 1, durationMs: 1000, level: 3, detail: { won: true, stars: 3 } }
    ]
  })
  const histMeta = textsOfClass(historyPage.render(historyPage.state), "game-hist-meta")
  assert.strictEqual(histMeta.length, 2, "应有两行：" + JSON.stringify(histMeta))
  // 关卡号在前、「未通关」在后 —— 与排行榜页同一种排列
  assert.ok(histMeta[0].indexOf("第 3 关 · 未通关") >= 0,
    "失败局应是「第 3 关 · 未通关」，实际：" + histMeta[0])
  assert.ok(histMeta[1].indexOf("第 3 关 · 3 星") >= 0,
    "通关局应是「第 3 关 · 3 星」，实际：" + histMeta[1])

  // 同样的数据在排行榜页上，顺序必须一模一样
  const leaderboardPage = loadPage("pages/leaderboard")
  leaderboardPage.state = Object.assign({}, leaderboardPage.data, {
    scores: [
      { id: 1, game: "match3", score: 2000, playedAt: 1, level: 3, detail: { won: false } },
      { id: 2, game: "match3", score: 3000, playedAt: 1, level: 3, detail: { won: true, stars: 3 } }
    ]
  })
  const rankMeta = textsOfClass(leaderboardPage.render(leaderboardPage.state), "game-rank-meta")
  assert.ok(rankMeta[0].indexOf("第 3 关 · 未通关") >= 0,
    "排行榜失败局应是「第 3 关 · 未通关」，实际：" + rankMeta[0])
  assert.ok(rankMeta[1].indexOf("第 3 关 · 3 星") >= 0,
    "排行榜通关局应是「第 3 关 · 3 星」，实际：" + rankMeta[1])
})

test("历史页空态时给出提示", function () {
  const page = loadPage("pages/history")
  page.state = Object.assign({}, page.data, { history: [] })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("还没有记录") >= 0, "应有空态提示：" + text.slice(0, 200))
})

test("历史页也显示关卡 / 难度文案（与排行榜页信息量一致）", function () {
  const page = loadPage("pages/history")
  page.state = Object.assign({}, page.data, {
    history: [
      { id: 1, game: "match3", score: 3000, playedAt: 1, durationMs: 1000, level: 3 },
      // 数独 level 2（困难）—— level 1 是歧义值，不显示
      { id: 2, game: "sudoku", score: 200, playedAt: 1, durationMs: 1000, level: 2 }
    ]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("第 3 关") >= 0, "历史页应显示关卡号：" + text.slice(0, 200))
  assert.ok(text.indexOf("难度 困难") >= 0, "历史页应显示难度名：" + text.slice(0, 200))
})

test("历史页数独歧义值不显示难度文案（宁可少显示也不要显示错）", function () {
  const page = loadPage("pages/history")
  page.state = Object.assign({}, page.data, {
    history: [{ id: 1, game: "sudoku", score: 100, playedAt: 1, durationMs: 1000, level: 1 }]
  })
  const text = page.render(page.state).textContent
  assert.ok(text.indexOf("难度") < 0, "歧义值不该显示难度文案：" + text.slice(0, 200))
  assert.ok(text.indexOf("中等") < 0, "老简单局不该显示成「难度 中等」：" + text.slice(0, 200))
})
