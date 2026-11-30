"use strict"
/**
 * games-api.test.js —— 游戏接口（起真服务打 HTTP）
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { DatabaseSync } = require("node:sqlite")

const { createApp } = require("../../server/app.js")
const { openDb } = require("../../server/games-db.js")

/** 起一个带游戏接口的临时服务 */
function startServer () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-"))
  const db = openDb(path.join(dir, "test.db"))
  const app = createApp({ gamesDb: db })
  return app.listen(0).then(function (port) {
    return { base: "http://127.0.0.1:" + port, app: app, db: db, dir: dir }
  })
}

/**
 * 起一个用假 db 句柄的服务（模拟数据库抛异常）。
 * @param {object} fakeDb 假 db：方法被调用时抛普通 Error
 * @returns {Promise<object>}
 */
function startServerWithFakeDb (fakeDb) {
  const app = createApp({ gamesDb: fakeDb })
  return app.listen(0).then(function (port) {
    return { base: "http://127.0.0.1:" + port, app: app }
  })
}

/**
 * 造一个「调用即抛错」的假 db。
 * @returns {object}
 */
function makeThrowingDb () {
  const boom = function () { throw new Error("模拟数据库故障") }
  return {
    insertScore: boom,
    getScores: boom,
    getStats: boom,
    getHistory: boom,
    getProgress: boom,
    setProgress: boom,
    getAchievements: boom,
    unlockAchievement: boom,
    getOverview: boom,
    getMeta: boom,
    setMeta: boom,
    close: function () {}
  }
}

/**
 * 关掉临时服务。
 *
 * fetch 走的是 keep-alive 连接，server.close() 会等连接结束才回调，
 * 所以先 closeAllConnections() 断开残留连接，测试进程才能退出。
 *
 * app.close() 也会关掉 gamesDb —— 这里是幂等的收尾，
 * 重复 close 不会抛「already closed」。
 * @param {object} s startServer 的返回值
 * @returns {Promise<void>}
 */
function stopServer (s) {
  s.app.server.closeAllConnections()
  return s.app.close().then(function () {
    // app.close() 已经关过库了，这里再关一次只是兜底 —— 要吞掉 already closed
    try { s.db.close() } catch (e) { /* 已关闭 */ }
  })
}

/** 发一个 JSON 请求 */
function req (base, method, route, body) {
  const opts = { method: method, headers: {} }
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json"
    opts.body = JSON.stringify(body)
  }
  return fetch(base + route, opts).then(function (r) {
    return r.json().then(function (j) { return { status: r.status, body: j } })
  })
}

test("写入一局成绩后能读排行榜", async function () {
  const s = await startServer()
  try {
    const w = await req(s.base, "POST", "/api/games/scores", {
      game: "snake", score: 250, durationMs: 30000
    })
    assert.strictEqual(w.status, 200)
    assert.strictEqual(w.body.ok, true)
    assert.strictEqual(w.body.isBest, true)
    assert.strictEqual(w.body.rank, 1)

    const r = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(r.body.scores.length, 1)
    assert.strictEqual(r.body.scores[0].score, 250)
  } finally { await stopServer(s) }
})

test("统计接口返回最高分与局数", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 100, durationMs: 1000 })
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 300, durationMs: 1000 })
    const r = await req(s.base, "GET", "/api/games/scores/stats?game=snake")
    assert.strictEqual(r.body.stats.best, 300)
    assert.strictEqual(r.body.stats.plays, 2)
    assert.strictEqual(r.body.stats.avg, 200)
  } finally { await stopServer(s) }
})

test("历史接口按时间倒序", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 1, durationMs: 1000 })
    await req(s.base, "POST", "/api/games/scores", { game: "tetris", score: 2, durationMs: 1000 })
    const r = await req(s.base, "GET", "/api/games/history")
    assert.strictEqual(r.body.history.length, 2)
    assert.ok(r.body.history[0].playedAt >= r.body.history[1].playedAt)
  } finally { await stopServer(s) }
})

test("进度能写能读", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/progress", {
      game: "sudoku", key: "chapter:1", value: { unlocked: true, stars: 2 }
    })
    const r = await req(s.base, "GET", "/api/games/progress?game=sudoku")
    assert.deepStrictEqual(r.body.progress["chapter:1"], { unlocked: true, stars: 2 })
  } finally { await stopServer(s) }
})

test("成就能解锁，重复解锁返回 unlocked:false", async function () {
  const s = await startServer()
  try {
    const a = await req(s.base, "POST", "/api/games/achievements", { id: "snake_score_100" })
    assert.strictEqual(a.body.unlocked, true)
    const b = await req(s.base, "POST", "/api/games/achievements", { id: "snake_score_100" })
    assert.strictEqual(b.body.unlocked, false)
  } finally { await stopServer(s) }
})

test("overview 返回各游戏汇总", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 100, durationMs: 1000 })
    const r = await req(s.base, "GET", "/api/games/overview")
    assert.strictEqual(r.body.overview.snake.best, 100)
  } finally { await stopServer(s) }
})

test("meta 能写能读，没有的键返回 value:null", async function () {
  const s = await startServer()
  try {
    const miss = await req(s.base, "GET", "/api/games/meta?key=migrated_from_localstorage")
    assert.strictEqual(miss.status, 200)
    assert.strictEqual(miss.body.ok, true)
    assert.strictEqual(miss.body.value, null)

    const w = await req(s.base, "POST", "/api/games/meta", { key: "migrated_from_localstorage", value: "v1" })
    assert.strictEqual(w.status, 200)
    assert.strictEqual(w.body.ok, true)

    const r = await req(s.base, "GET", "/api/games/meta?key=migrated_from_localstorage")
    assert.strictEqual(r.body.value, "v1")

    // 覆盖写
    await req(s.base, "POST", "/api/games/meta", { key: "migrated_from_localstorage", value: "v2" })
    const r2 = await req(s.base, "GET", "/api/games/meta?key=migrated_from_localstorage")
    assert.strictEqual(r2.body.value, "v2")
  } finally { await stopServer(s) }
})

test("meta 接口缺 key 时返回 400", async function () {
  const s = await startServer()
  try {
    const g = await req(s.base, "GET", "/api/games/meta")
    assert.strictEqual(g.status, 400)
    assert.strictEqual(g.body.ok, false)

    const p = await req(s.base, "POST", "/api/games/meta", { value: "v1" })
    assert.strictEqual(p.status, 400)
    assert.strictEqual(p.body.ok, false)
  } finally { await stopServer(s) }
})

test("meta 接口数据库抛异常时返回 500", async function () {
  const s = await startServerWithFakeDb(makeThrowingDb())
  try {
    // 用白名单内的键名 —— 否则会先被键名白名单挡下（400），测不到数据库异常
    const g = await req(s.base, "GET", "/api/games/meta?key=migrated_from_localstorage")
    assert.strictEqual(g.status, 500)
    assert.strictEqual(g.body.ok, false)

    const p = await req(s.base, "POST", "/api/games/meta", {
      key: "migrated_from_localstorage", value: "v"
    })
    assert.strictEqual(p.status, 500)
    assert.strictEqual(p.body.ok, false)
  } finally { await stopServer(s) }
})

test("meta 接口拒绝白名单之外的键名", async function () {
  const s = await startServer()
  try {
    // 白名单只放行迁移标记本身和它的「已迁条目」前缀。
    // 不加白名单的话，一个 POST 就能把整体迁移标记永久关掉。
    const bad = await req(s.base, "POST", "/api/games/meta", {
      key: "migrated_from_localstorage", value: "v1"
    })
    assert.strictEqual(bad.status, 200, "迁移标记本身要放行")

    const evil = await req(s.base, "POST", "/api/games/meta", {
      key: "some_other_key", value: "x"
    })
    assert.strictEqual(evil.status, 400, "白名单外的键名要 400")
    assert.strictEqual(evil.body.ok, false)

    // 读也要挡 —— 不然还能读别人的 meta
    const evilGet = await req(s.base, "GET", "/api/games/meta?key=some_other_key")
    assert.strictEqual(evilGet.status, 400)

    // 被挡下的键不该真的写进库
    const read = await req(s.base, "GET", "/api/games/meta?key=some_other_key")
    assert.strictEqual(read.status, 400)
  } finally { await stopServer(s) }
})

test("meta 接口放行迁移标记的 .done: 前缀键", async function () {
  const s = await startServer()
  try {
    const w = await req(s.base, "POST", "/api/games/meta", {
      key: "migrated_from_localstorage.done:score:sudoku", value: "1"
    })
    assert.strictEqual(w.status, 200)

    const r = await req(s.base, "GET", "/api/games/meta?key=migrated_from_localstorage.done:score:sudoku")
    assert.strictEqual(r.status, 200)
    assert.strictEqual(r.body.value, "1")
  } finally { await stopServer(s) }
})

test("meta 接口拒绝只有前缀没有条目标识的键", async function () {
  const s = await startServer()
  try {
    const w = await req(s.base, "POST", "/api/games/meta", {
      key: "migrated_from_localstorage.done:", value: "1"
    })
    assert.strictEqual(w.status, 400)
  } finally { await stopServer(s) }
})

test("meta 接口拒绝过长的 value", async function () {
  const s = await startServer()
  try {
    const long = "x".repeat(257)
    const w = await req(s.base, "POST", "/api/games/meta", {
      key: "migrated_from_localstorage", value: long
    })
    assert.strictEqual(w.status, 400, "超过 256 字符的 value 要 400")

    // 刚好 256 字符要放行
    const okLen = "x".repeat(256)
    const w2 = await req(s.base, "POST", "/api/games/meta", {
      key: "migrated_from_localstorage", value: okLen
    })
    assert.strictEqual(w2.status, 200)
  } finally { await stopServer(s) }
})

test("非法 JSON 返回 400", async function () {
  const s = await startServer()
  try {
    const r = await fetch(s.base + "/api/games/scores", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{ 这不是 JSON"
    })
    assert.strictEqual(r.status, 400)
  } finally { await stopServer(s) }
})

test("缺 game 字段返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "POST", "/api/games/scores", { score: 100 })
    assert.strictEqual(r.status, 400)
  } finally { await stopServer(s) }
})

/* ------------------------------------------------------------
 * 以下是错误路径与边界用例
 * ---------------------------------------------------------- */

test("排行榜缺 game 参数返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "GET", "/api/games/scores")
    assert.strictEqual(r.status, 400)
    assert.strictEqual(r.body.ok, false)
  } finally { await stopServer(s) }
})

test("统计接口缺 game 参数返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "GET", "/api/games/scores/stats")
    assert.strictEqual(r.status, 400)
    assert.strictEqual(r.body.ok, false)
  } finally { await stopServer(s) }
})

test("进度接口缺 game 参数返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "GET", "/api/games/progress")
    assert.strictEqual(r.status, 400)
    assert.strictEqual(r.body.ok, false)
  } finally { await stopServer(s) }
})

test("写进度缺 key 字段返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "POST", "/api/games/progress", { game: "sudoku" })
    assert.strictEqual(r.status, 400)
    assert.strictEqual(r.body.ok, false)
  } finally { await stopServer(s) }
})

test("解锁成就缺 id 字段返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "POST", "/api/games/achievements", { game: "snake" })
    assert.strictEqual(r.status, 400)
    assert.strictEqual(r.body.ok, false)
  } finally { await stopServer(s) }
})

test("数据库抛异常时三个写接口都返回 500", async function () {
  const s = await startServerWithFakeDb(makeThrowingDb())
  try {
    const a = await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 100 })
    assert.strictEqual(a.status, 500)
    assert.strictEqual(a.body.ok, false)

    const b = await req(s.base, "POST", "/api/games/progress", { game: "snake", key: "k", value: 1 })
    assert.strictEqual(b.status, 500)
    assert.strictEqual(b.body.ok, false)

    const c = await req(s.base, "POST", "/api/games/achievements", { id: "x" })
    assert.strictEqual(c.status, 500)
    assert.strictEqual(c.body.ok, false)
  } finally { await stopServer(s) }
})

test("历史接口支持 from / to / limit 过滤", async function () {
  const s = await startServer()
  try {
    // 直接写库，构造可控的 played_at
    const now = Date.now()
    s.db.insertScore({ game: "snake", score: 10, durationMs: 1 })
    s.db.insertScore({ game: "snake", score: 20, durationMs: 1 })
    s.db.insertScore({ game: "tetris", score: 30, durationMs: 1 })

    // limit 截断
    const lim = await req(s.base, "GET", "/api/games/history?limit=2")
    assert.strictEqual(lim.status, 200)
    assert.strictEqual(lim.body.history.length, 2)

    // game 过滤
    const byGame = await req(s.base, "GET", "/api/games/history?game=snake")
    assert.strictEqual(byGame.body.history.length, 2)
    assert.ok(byGame.body.history.every(function (h) { return h.game === "snake" }))

    // from 过滤：只保留 played_at >= from 的
    const future = await req(s.base, "GET", "/api/games/history?from=" + (now + 60000))
    assert.strictEqual(future.body.history.length, 0)

    // to 过滤：只保留 played_at <= to 的
    const past = await req(s.base, "GET", "/api/games/history?to=" + (now - 60000))
    assert.strictEqual(past.body.history.length, 0)

    // from + to 同时给出 —— 落在区间内的才返回
    const inRange = await req(s.base, "GET",
      "/api/games/history?from=" + (now - 60000) + "&to=" + (now + 60000))
    assert.strictEqual(inRange.body.history.length, 3)

    // from 在 to 之后 —— 空区间
    const empty = await req(s.base, "GET",
      "/api/games/history?from=" + (now + 60000) + "&to=" + (now - 60000))
    assert.strictEqual(empty.body.history.length, 0)
  } finally { await stopServer(s) }
})

test("score 非数字返回 400，不写入任何记录", async function () {
  const s = await startServer()
  try {
    const bad = await req(s.base, "POST", "/api/games/scores", { game: "snake", score: "abc" })
    assert.strictEqual(bad.status, 400)
    assert.strictEqual(bad.body.ok, false)

    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores.length, 0)
  } finally { await stopServer(s) }
})

test("score 缺失、null、NaN、Infinity 都返回 400", async function () {
  const s = await startServer()
  try {
    const cases = [
      { game: "snake" },
      { game: "snake", score: null },
      { game: "snake", score: "NaN" },
      { game: "snake", score: "Infinity" },
      { game: "snake", score: {} },
      { game: "snake", score: [] }
    ]
    for (const c of cases) {
      const r = await req(s.base, "POST", "/api/games/scores", c)
      assert.strictEqual(r.status, 400, "score=" + JSON.stringify(c.score) + " 应当 400")
    }
    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores.length, 0)
  } finally { await stopServer(s) }
})

test("score 为负数返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "POST", "/api/games/scores", { game: "snake", score: -1 })
    assert.strictEqual(r.status, 400)
    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores.length, 0)
  } finally { await stopServer(s) }
})

test("score 支持数字字符串，且能正常入库", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "POST", "/api/games/scores", { game: "snake", score: "250" })
    assert.strictEqual(r.status, 200)
    assert.strictEqual(r.body.score, 250)
  } finally { await stopServer(s) }
})

test("durationMs 非法返回 400，缺失按 0 处理", async function () {
  const s = await startServer()
  try {
    const bad = await req(s.base, "POST", "/api/games/scores", {
      game: "snake", score: 10, durationMs: "abc"
    })
    assert.strictEqual(bad.status, 400)

    const ok = await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 10 })
    assert.strictEqual(ok.status, 200)
    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores[0].durationMs, 0)
  } finally { await stopServer(s) }
})

test("请求体超限时返回 400，客户端能收到响应", async function () {
  const s = await startServer()
  try {
    // 200KB 远超 64KB 上限
    const big = JSON.stringify({ game: "snake", score: 1, detail: "x".repeat(200 * 1024) })
    const r = await fetch(s.base + "/api/games/scores", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: big
    })
    // 关键：不是 fetch failed，而是真的收到 400
    assert.strictEqual(r.status, 400)
    const j = await r.json()
    assert.strictEqual(j.ok, false)
    // 超限的请求不该写进库里
    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores.length, 0)
  } finally { await stopServer(s) }
})

test("createApp 无参调用不建库，第一次访问游戏接口才开库", async function () {
  const app = createApp()
  try {
    // 构造后还没开库
    assert.strictEqual(app.gamesDb, null)
    assert.strictEqual(app.getGamesDb(), null)
  } finally {
    app.server.closeAllConnections()
    await app.close()
  }
})

test("createApp 传入 gamesDb 时用它，且 close() 幂等不抛 already closed", async function () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-"))
  const db = openDb(path.join(dir, "test.db"))
  const app = createApp({ gamesDb: db })
  const port = await app.listen(0)
  const base = "http://127.0.0.1:" + port
  try {
    const r = await req(base, "POST", "/api/games/scores", { game: "snake", score: 7 })
    assert.strictEqual(r.status, 200)
  } finally {
    app.server.closeAllConnections()
    await app.close()
  }
  // app.close() 已经把 db 关了 —— 再操作这个库应当失败（说明确实关掉了）
  assert.throws(function () { db.prepare("SELECT 1") })
  // 再次 app.close() 不该抛「already closed」
  await assert.doesNotReject(app.close())
})

test("懒加载开库失败时接口返回 500，服务本身照常起得来", async function () {
  // 把默认库路径指到一个「是目录」的位置 —— DatabaseSync 打开它必然失败
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-"))
  const badPath = path.join(dir, "not-a-db")
  fs.mkdirSync(badPath)
  const oldPath = process.env.GAMES_DB_PATH
  process.env.GAMES_DB_PATH = badPath
  const app = createApp()
  try {
    // 服务能起得来（没在构造期就崩）
    const port = await app.listen(0)
    const base = "http://127.0.0.1:" + port
    const r = await req(base, "GET", "/api/games/overview")
    assert.strictEqual(r.status, 500)
    // 错误响应带 error 字段（具体文案不重要）
    assert.ok(typeof r.body.error === "string" && r.body.error.length > 0)
    // 别的接口照常工作 —— 服务没被拖垮
    const h = await fetch(base + "/api/health")
    assert.strictEqual(h.status, 200)
  } finally {
    app.server.closeAllConnections()
    await app.close()
    if (oldPath === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = oldPath
  }
})

/* ------------------------------------------------------------
 * 以下是「服务端按条目标识去重」的接口层用例
 * ---------------------------------------------------------- */

test("写两条一样的迁移成绩，接口层库里只有一条", async function () {
  const s = await startServer()
  try {
    const rec = {
      game: "snake",
      score: 320,
      durationMs: 0,
      detail: { migrated: true, from: "localStorage", itemKey: "score:snake" }
    }
    const a = await req(s.base, "POST", "/api/games/scores", rec)
    const b = await req(s.base, "POST", "/api/games/scores", rec)
    assert.strictEqual(a.status, 200)
    assert.strictEqual(b.status, 200)

    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores.length, 1, "同一条迁移记录只能入库一次")
    const stats = await req(s.base, "GET", "/api/games/scores/stats?game=snake")
    assert.strictEqual(stats.body.stats.plays, 1, "局数不能翻倍")
  } finally { await stopServer(s) }
})

test("第二次写同一条迁移成绩时返回 deduped:true", async function () {
  const s = await startServer()
  try {
    const rec = {
      game: "snake",
      score: 320,
      durationMs: 0,
      detail: { migrated: true, from: "localStorage", itemKey: "score:snake" }
    }
    const a = await req(s.base, "POST", "/api/games/scores", rec)
    const b = await req(s.base, "POST", "/api/games/scores", rec)
    assert.strictEqual(a.body.deduped, false, "第一次是插入，不是去重")
    assert.strictEqual(b.body.deduped, true, "第二次命中已有行，要报 deduped")
    assert.strictEqual(a.body.id, b.body.id, "两次写的是同一行")
  } finally { await stopServer(s) }
})

test("正常写入的成绩不走去重（两次写入就是两局）", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 100, durationMs: 1000 })
    const r = await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 100, durationMs: 1000 })
    assert.strictEqual(r.body.deduped, false)
    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores.length, 2, "正常成绩不能被去重")
  } finally { await stopServer(s) }
})

test("老库里同一条迁移记录分数不同时，开库后接口层返回的是最高分", async function () {
  // 复审 Critical 1 的接口层表现：合并历史重复行不能把用户的高分抹掉
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-legacy-"))
  const file = path.join(dir, "test.db")
  const raw = new DatabaseSync(file)
  raw.exec(
    "CREATE TABLE scores (" +
    "id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, score INTEGER NOT NULL, " +
    "level INTEGER, duration_ms INTEGER NOT NULL DEFAULT 0, steps INTEGER, hints INTEGER, " +
    "detail TEXT, played_at INTEGER NOT NULL)"
  )
  const detail = JSON.stringify({ migrated: true, from: "localStorage", itemKey: "score:snake" })
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, detail, 1000)
  ins.run("snake", 320, null, 0, null, null, detail, 2000)
  raw.close()

  const db = openDb(file)
  const app = createApp({ gamesDb: db })
  const port = await app.listen(0)
  const base = "http://127.0.0.1:" + port
  try {
    const list = await req(base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.status, 200)
    assert.strictEqual(list.body.scores.length, 1, "重复的迁移行要合并成一条")
    assert.strictEqual(list.body.scores[0].score, 320, "接口层也必须返回最高分")
    const stats = await req(base, "GET", "/api/games/scores/stats?game=snake")
    assert.strictEqual(stats.body.stats.best, 320)
    assert.strictEqual(stats.body.stats.plays, 1)
  } finally {
    app.server.closeAllConnections()
    await app.close()
  }
})

test("库里有未回填的重复迁移行时，开库不会让游戏接口 500", async function () {
  // 复审 Critical 2 的接口层表现：二次开库撞唯一约束 → 整个游戏模块 500
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-reopen-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  // 模拟外部工具插进来的未回填行
  const raw = new DatabaseSync(file)
  const detail = JSON.stringify({ migrated: true, from: "localStorage", itemKey: "score:snake" })
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, detail, 1000, null)
  ins.run("snake", 320, null, 0, null, null, detail, 2000, null)
  raw.close()

  // 这一步不能抛 —— 抛了应用起不来
  const db = openDb(file)
  const app = createApp({ gamesDb: db })
  const port = await app.listen(0)
  const base = "http://127.0.0.1:" + port
  try {
    const list = await req(base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.status, 200, "游戏接口不能 500")
    assert.strictEqual(list.body.scores.length, 1)
    assert.strictEqual(list.body.scores[0].score, 320, "并且保留最高分")
  } finally {
    app.server.closeAllConnections()
    await app.close()
  }
})

test("唯一索引建不出来时，写迁移成绩的接口不返回 500", async function () {
  // 复审 Important 的接口层表现：唯一索引缺失时 insertScore 的 upsert 分支
  // 会抛 "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint"
  // → 迁移接口 500 → migrateFromLocalStorage 记 failed → 老键保留
  // → 每轮都重试、每轮都失败 → 用户的老数据永远迁不走。
  //
  // 期望：索引缺失时退化成裸 INSERT —— 迁移成绩写得进去，接口返回 200。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-degrade-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  // 造一个「唯一索引建不出来」的库：
  // 两行同 (game, migrated_item)，但 detail 为空 —— 合并步骤看不到它们，
  // 于是 CREATE UNIQUE INDEX 必然失败。
  const raw = new DatabaseSync(file)
  raw.exec("DROP INDEX IF EXISTS idx_scores_migrated_item")
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, null, 1000, "score:snake")
  ins.run("snake", 320, null, 0, null, null, null, 2000, "score:snake")
  raw.close()

  const warns = []
  const origWarn = console.warn
  console.warn = function (msg) { warns.push(String(msg)) }
  let db = null
  try {
    db = openDb(file)
  } finally {
    console.warn = origWarn
  }
  const app = createApp({ gamesDb: db })
  const port = await app.listen(0)
  const base = "http://127.0.0.1:" + port
  try {
    assert.ok(warns.length > 0, "应该有警告 —— 让问题看得见")

    // 关键断言：写迁移成绩的接口不能 500
    const w = await req(base, "POST", "/api/games/scores", {
      game: "snake",
      score: 500,
      durationMs: 1000,
      detail: { migrated: true, from: "localStorage", itemKey: "score:snake" }
    })
    assert.strictEqual(w.status, 200, "索引缺失时写迁移成绩不能 500 —— 500 会让老数据永远迁不走")
    assert.strictEqual(w.body.ok, true)
    assert.ok(w.body.id > 0, "迁移成绩要真的写进去")

    // 正常成绩的接口也不能受影响
    const w2 = await req(base, "POST", "/api/games/scores", {
      game: "snake", score: 50, durationMs: 1000
    })
    assert.strictEqual(w2.status, 200, "正常成绩的写入不能受影响")

    // 库里查得到新写的迁移成绩
    const list = await req(base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.status, 200)
    assert.ok(
      list.body.scores.some(function (x) { return x.score === 500 }),
      "迁移成绩要能在排行榜里查到"
    )
  } finally {
    app.server.closeAllConnections()
    await app.close()
  }
})

test("唯一索引在运行期被删掉后，写迁移成绩的接口不返回 500", async function () {
  // 复审 Important 1 的接口层表现：
  // hasUniqueIndex 只是 openDb 那一刻的**一次性快照**。
  // 索引在开库之后被外部删掉 → upsert 分支照抛
  // "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint"
  // → 接口 500 → migrateFromLocalStorage 记 failed → 老键保留
  // → 每轮都重试、每轮都失败 → **用户的老数据永远迁不走**。
  //
  // 期望：upsert 抛了之后重新探测一次索引，确认索引真不在了 → 转裸 INSERT
  // → 接口返回 200。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-rundrop-"))
  const file = path.join(dir, "test.db")
  const db = openDb(file)
  const app = createApp({ gamesDb: db })
  const port = await app.listen(0)
  const base = "http://127.0.0.1:" + port
  try {
    // 外部把唯一索引删掉（模拟外部工具 / 手工修库）
    const raw = new DatabaseSync(file)
    raw.exec("DROP INDEX idx_scores_migrated_item")
    raw.close()

    // 关键断言：写迁移成绩不能 500
    const w = await req(base, "POST", "/api/games/scores", {
      game: "snake",
      score: 500,
      durationMs: 1000,
      detail: { migrated: true, from: "localStorage", itemKey: "score:snake" }
    })
    assert.strictEqual(w.status, 200,
      "索引运行期消失时写迁移成绩不能 500 —— 500 会让老数据永远迁不走")
    assert.strictEqual(w.body.ok, true)
    assert.ok(w.body.id > 0, "迁移成绩要真的写进去")

    // 正常成绩的接口也不受影响
    const w2 = await req(base, "POST", "/api/games/scores", {
      game: "snake", score: 50, durationMs: 1000
    })
    assert.strictEqual(w2.status, 200, "正常成绩的写入不能受影响")

    // 库里查得到新写的迁移成绩
    const list = await req(base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.status, 200)
    assert.ok(
      list.body.scores.some(function (x) { return x.score === 500 }),
      "迁移成绩要能在排行榜里查到"
    )
  } finally {
    app.server.closeAllConnections()
    await app.close()
  }
})

// ==================== 清空接口 ====================

test("DELETE /api/games/scores 清空全部成绩、进度与成就", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 250, durationMs: 30000 })
    await req(s.base, "POST", "/api/games/scores", { game: "match3", score: 800, durationMs: 30000 })
    await req(s.base, "POST", "/api/games/progress", { game: "sudoku", key: "c1", value: { stars: 3 } })
    await req(s.base, "POST", "/api/games/achievements", { id: "snake_first_blood" })

    const before = await req(s.base, "GET", "/api/games/overview")
    assert.ok(before.body.overview.snake, "清空前应有成绩")

    const d = await req(s.base, "DELETE", "/api/games/scores")
    assert.strictEqual(d.status, 200)
    assert.strictEqual(d.body.ok, true)
    assert.strictEqual(d.body.scores, 2, "应清掉 2 条成绩")
    assert.strictEqual(d.body.progress, 1, "应清掉 1 条进度")
    assert.strictEqual(d.body.achievements, 1, "应清掉 1 个成就")

    const after = await req(s.base, "GET", "/api/games/overview")
    assert.deepStrictEqual(after.body.overview, {}, "清空后汇总应为空")

    const list = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(list.body.scores.length, 0, "清空后排行榜应为空")

    const ach = await req(s.base, "GET", "/api/games/achievements")
    assert.strictEqual(ach.body.achievements.length, 0, "清空后成就应为空")
  } finally { await stopServer(s) }
})

test("DELETE /api/games/scores?game=xxx 只清那个游戏", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 250, durationMs: 30000 })
    await req(s.base, "POST", "/api/games/scores", { game: "match3", score: 800, durationMs: 30000 })
    await req(s.base, "POST", "/api/games/achievements", { id: "snake_first_blood" })

    const d = await req(s.base, "DELETE", "/api/games/scores?game=snake")
    assert.strictEqual(d.status, 200)
    assert.strictEqual(d.body.scores, 1, "只该清 1 条成绩")
    assert.strictEqual(d.body.achievements, 0, "带 game 时不该清成就")

    const snake = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(snake.body.scores.length, 0)
    const match3 = await req(s.base, "GET", "/api/games/scores?game=match3")
    assert.strictEqual(match3.body.scores.length, 1, "别的游戏不该被动")
    const ach = await req(s.base, "GET", "/api/games/achievements")
    assert.strictEqual(ach.body.achievements.length, 1, "带 game 时成就该保留")
  } finally { await stopServer(s) }
})

test("DELETE /api/games/scores 在空库上不报错", async function () {
  const s = await startServer()
  try {
    const d = await req(s.base, "DELETE", "/api/games/scores")
    assert.strictEqual(d.status, 200)
    assert.strictEqual(d.body.ok, true)
    assert.strictEqual(d.body.scores, 0)
  } finally { await stopServer(s) }
})
