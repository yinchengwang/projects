"use strict"
/**
 * games-api.test.js —— 游戏接口（起真服务打 HTTP）
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")

const { createApp } = require("../server/app.js")
const { openDb } = require("../server/games-db.js")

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
 * 关掉临时服务。
 *
 * fetch 走的是 keep-alive 连接，server.close() 会等连接结束才回调，
 * 所以先 closeAllConnections() 断开残留连接，测试进程才能退出。
 * @param {object} s startServer 的返回值
 * @returns {Promise<void>}
 */
function stopServer (s) {
  s.app.server.closeAllConnections()
  return s.app.close().then(function () { s.db.close() })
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
