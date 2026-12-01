"use strict"
/**
 * isolation.test.js —— P3b 跨用户隔离
 *
 * 覆盖：成绩/进度/成就按 req.userId 隔离、否认客户端伪造 user_id、
 * 越权访问他人照片 403、上传镜像按用户分目录、study 记录按用户隔离。
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const http = require("node:http")
const { createAuth } = require("../../server/auth.js")
const { createApp } = require("../../server/app.js")
const { openDb: openStudyDb, createStore: createStudyStore, withUser } = require("../../server/study/db.js")
const { openDb: openGamesDb } = require("../../server/games-db.js")

function request (server, method, p, body, cookie, headers) {
  return new Promise(function (resolve, reject) {
    const addr = server.address()
    const h = Object.assign({}, headers || {})
    if (body) h["content-type"] = "application/json"
    if (cookie) h.cookie = cookie
    const payload = body ? JSON.stringify(body) : null
    if (payload) h["content-length"] = Buffer.byteLength(payload)
    const req = http.request({ host: "127.0.0.1", port: addr.port, method, path: p, headers: h }, function (res) {
      const chunks = []
      res.on("data", function (c) { chunks.push(c) })
      res.on("end", function () {
        resolve({ status: res.statusCode, body: Buffer.concat(chunks).toString("utf8"), headers: res.headers })
      })
    })
    req.on("error", reject)
    if (payload) req.write(payload)
    req.end()
  })
}

function makeApp (t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-isolate-"))
  if (t && typeof t.after === "function") {
    t.after(function () {
      try { fs.rmSync(dir, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 }) } catch (e) {}
    })
  }
  const auth = createAuth(path.join(dir, "auth.db"), "s")
  auth.createUser("a@e.com", "p")
  auth.createUser("b@e.com", "p")
  const app = createApp({
    routes: [], auth: auth, studyDbPath: ":memory:",
    gamesDb: openGamesDb(path.join(dir, "games.db")),
    config: { dataDir: dir, trustProxy: false }
  })
  return { app: app, auth: auth, dir: dir }
}

function cookieFor (res) {
  const raw = res.headers["set-cookie"]
  const list = Array.isArray(raw) ? raw : [raw]
  for (const item of list) {
    if (!item) continue
    const m = /^upup_session=([^;]*)/.exec(item)
    if (m && m[1]) return "upup_session=" + m[1]
  }
  throw new Error("没有拿到登录 cookie")
}

test("games：两个账号的成绩 / 进度 / 成就互不可见；伪造 user_id 无效", async function (t) {
  const ctx = makeApp(t)
  await ctx.app.listen(0)
  try {
    const a = cookieFor(await request(ctx.app.server, "POST", "/api/login", { email: "a@e.com", password: "p" }))
    const b = cookieFor(await request(ctx.app.server, "POST", "/api/login", { email: "b@e.com", password: "p" }))

    await request(ctx.app.server, "POST", "/api/games/scores", { game: "snake", score: 100 }, a)
    await request(ctx.app.server, "POST", "/api/games/progress", { game: "snake", key: "k", value: { lv: 2 } }, a)
    await request(ctx.app.server, "POST", "/api/games/achievements", { id: "first" }, a)
    // 伪造 user_id 不应把 B 的写入算到 A
    await request(ctx.app.server, "POST", "/api/games/scores", { game: "snake", score: 999, user_id: 1 }, b)

    const listA = JSON.parse((await request(ctx.app.server, "GET", "/api/games/scores?game=snake", null, a)).body)
    const listB = JSON.parse((await request(ctx.app.server, "GET", "/api/games/scores?game=snake", null, b)).body)
    assert.equal(listA.scores.length, 1)
    assert.equal(listA.scores[0].score, 100)
    // 伪造的 user_id 被忽略：B 的成绩记在 B 名下，不进 A 的桶
    assert.equal(listB.scores.length, 1)
    assert.equal(listB.scores[0].score, 999)
    assert.equal(listA.scores.length, 1, "A 不应被 B 的伪造写入污染")

    const progB = JSON.parse((await request(ctx.app.server, "GET", "/api/games/progress?game=snake", null, b)).body)
    assert.deepEqual(progB.progress, {}, "B 看不到 A 的关卡进度")
    const achB = JSON.parse((await request(ctx.app.server, "GET", "/api/games/achievements", null, b)).body)
    assert.deepEqual(achB.achievements, [], "B 看不到 A 的成就")
    const overviewA = JSON.parse((await request(ctx.app.server, "GET", "/api/games/overview", null, a)).body)
    assert.ok(overviewA.overview.snake, "A 的汇总里有 snake")
  } finally { await ctx.app.close() }
})

test("uploads：匿名 401；越权读他人照片 403；按用户目录隔离", async function (t) {
  const ctx = makeApp(t)
  await ctx.app.listen(0)
  try {
    let r = await request(ctx.app.server, "POST", "/api/uploads", { data: Buffer.from("hi").toString("base64") })
    assert.equal(r.status, 401)

    const a = cookieFor(await request(ctx.app.server, "POST", "/api/login", { email: "a@e.com", password: "p" }))
    const b = cookieFor(await request(ctx.app.server, "POST", "/api/login", { email: "b@e.com", password: "p" }))
    const up = await request(ctx.app.server, "POST", "/api/uploads",
      { data: Buffer.from([137, 80, 78, 71, 13, 10, 26, 10, 1, 2, 3]).toString("base64") }, a)
    assert.equal(up.status, 200)
    const body = JSON.parse(up.body)
    assert.ok(/^\/api\/uploads\/\d+\/[0-9a-f-]+\.png$/.test(body.url), body.url)
    const parts = body.url.split("/")
    const owner = parts[3]
    const file = parts[4]

    r = await request(ctx.app.server, "GET", body.url, null, a)
    assert.equal(r.status, 200)
    assert.ok(/^\/api\/uploads\/\d+\/[0-9a-f-]+\.png$/.test(body.url), body.url)

    // 越权：B 用 A 的 userId 读 → 403
    // B 用 B 的 cookie 访问 A 的 URL → 403（越权）
    r = await request(ctx.app.server, "GET", body.url, null, b)
    assert.equal(r.status, 403)
    const otherDir = path.join(ctx.dir, "uploads", owner === "1" ? "2" : "1")

    // 文件确实落在 A 的目录，不在 B 的目录
    assert.ok(fs.existsSync(path.join(ctx.dir, "uploads", owner, file)))
    if (fs.existsSync(otherDir)) assert.equal(fs.readdirSync(otherDir).indexOf(file), -1)
  } finally { await ctx.app.close() }
})

test("study：attempts / review_cards 按 withUser 隔离", function (t) {
  const db = openStudyDb(":memory:")
  const store = createStudyStore(db)
  const now = new Date().toISOString()
  withUser(1, function () {
    store.insertAttempt({ problem_id: "p1", ts: now, language: "cpp", code: "", verdict: "pass" })
    store.upsertReviewCard({ problem_id: "p1", easiness: 2.5, interval_days: 1, repetitions: 0, next_review_at: now, lapses: 0 })
  })
  withUser(2, function () {
    assert.equal(store.countAttempts(), 0, "用户2 不应看到用户1 的作答")
    assert.equal(store.getReviewCard("p1"), undefined, "用户2 不应看到用户1 的复习卡")
    store.insertAttempt({ problem_id: "p2", ts: now, language: "cpp", code: "", verdict: "pass" })
  })
  withUser(1, function () {
    assert.equal(store.countAttempts(), 1)
    assert.equal(store.listAttemptsByProblem("p1").length, 1)
    assert.equal(store.listAttemptsByProblem("p2").length, 0)
    assert.ok(store.getReviewCard("p1"))
  })
  db.close()
})
