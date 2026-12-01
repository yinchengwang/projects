"use strict"
/**
 * login.test.js —— 登录 / 登出接口与登录后的数据可用性
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const http = require("node:http")
const { createAuth } = require("../../server/auth.js")
const { createApp } = require("../../server/app.js")

function makeAuth (t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-login-"))
  if (t && typeof t.after === "function") {
    t.after(function () {
      try { fs.rmSync(dir, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 }) } catch (e) {}
    })
  }
  const auth = createAuth(path.join(dir, "auth.db"), "s")
  auth.createUser("a@e.com", "p")
  auth.createUser("b@e.com", "p")
  return auth
}

function request (server, method, p, body, cookie, extraHeaders) {
  return new Promise(function (resolve, reject) {
    const addr = server.address()
    const headers = Object.assign({}, extraHeaders || {})
    if (body) headers["content-type"] = "application/json"
    if (cookie) headers.cookie = cookie
    const payload = body ? JSON.stringify(body) : null
    if (payload) headers["content-length"] = Buffer.byteLength(payload)
    const req = http.request({ host: "127.0.0.1", port: addr.port, method, path: p, headers }, function (res) {
      let text = ""
      res.on("data", function (c) { text += c })
      res.on("end", function () {
        resolve({ status: res.statusCode, body: text, headers: res.headers })
      })
    })
    req.on("error", reject)
    if (payload) req.write(payload)
    req.end()
  })
}

function cookieFrom (res) {
  const raw = res.headers["set-cookie"]
  const list = Array.isArray(raw) ? raw : [raw]
  for (const item of list) {
    if (!item) continue
    const m = /^upup_session=([^;]*)/.exec(item)
    if (m) return { header: item, token: m[1] }
  }
  return { header: null, token: null }
}

test("登录成功返回 200 + HttpOnly/SameSite/Path/Max-Age cookie", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    const r = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    assert.equal(r.status, 200)
    assert.deepEqual(JSON.parse(r.body), { ok: true })
    const cookie = cookieFrom(r)
    assert.ok(cookie.token, "应下发 upup_session")
    assert.ok(/HttpOnly/.test(cookie.header), "cookie 必须 HttpOnly")
    assert.ok(/SameSite=Lax/i.test(cookie.header), "cookie 必须 SameSite=Lax")
    assert.ok(/Path=\//.test(cookie.header), "cookie 必须 Path=/")
    assert.ok(/Max-Age=2592000/.test(cookie.header), "cookie 应 30 天有效")
    assert.ok(!/Secure/.test(cookie.header), "HTTP 请求不应加 Secure")
  } finally { await app.close() }
})

test("登录失败返回 401 中文文案，且不下发 cookie", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    const r = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "wrong" })
    assert.equal(r.status, 401)
    assert.equal(JSON.parse(r.body).error, "邮箱或密码不正确")
    assert.equal(r.headers["set-cookie"], undefined, "失败不应下发 cookie")
    const unknown = await request(app.server, "POST", "/api/login", { email: "nobody@e.com", password: "p" })
    assert.equal(unknown.status, 401)
  } finally { await app.close() }
})

test("trustProxy + X-Forwarded-Proto=https 时 cookie 带 Secure", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({
    routes: [], auth: auth, studyDbPath: ":memory:",
    config: { dataDir: os.tmpdir(), trustProxy: true }
  })
  await app.listen(0)
  try {
    const r = await request(app.server, "POST", "/api/login",
      { email: "a@e.com", password: "p" }, null, { "x-forwarded-proto": "https" })
    assert.equal(r.status, 200)
    assert.ok(/Secure/.test(cookieFrom(r).header), "HTTPS 场景应加 Secure")
  } finally { await app.close() }
})

test("登出清 cookie（Max-Age=0）并注销服务端 session", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    const login = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    const token = cookieFrom(login).token
    const r = await request(app.server, "POST", "/api/logout", null, "upup_session=" + token)
    assert.equal(r.status, 200)
    const cookie = cookieFrom(r)
    assert.ok(/Max-Age=0/.test(cookie.header), "登出必须把 Max-Age 置 0")
    assert.equal(cookie.token, "", "登出应清空 cookie 值")
    assert.equal(auth.getUserId(token), null, "旧 token 在服务端应已失效")
  } finally { await app.close() }
})

test("登录后可读写 /api/data/db；登出（cookie 清掉）后再次 401", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    let r = await request(app.server, "GET", "/api/data/db")
    assert.equal(r.status, 401, "未登录必须 401")

    const login = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    const token = cookieFrom(login).token
    const cookie = "upup_session=" + token

    r = await request(app.server, "PATCH", "/api/data/db", { data: { todos: [{ id: 1 }] }, version: 0 }, cookie)
    assert.equal(r.status, 200)

    // 「另一台设备」：同一个 cookie 重新 GET 也应该拿到，模拟换设备后重新登录
    const relogin = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    const token2 = cookieFrom(relogin).token
    assert.notEqual(token2, token, "每次登录应换新 token")
    r = await request(app.server, "GET", "/api/data/db", null, "upup_session=" + token2)
    assert.equal(r.status, 200)
    assert.deepEqual(JSON.parse(r.body).data, { todos: [{ id: 1 }] }, "换设备登录应看到同一份数据")

    await request(app.server, "POST", "/api/logout", null, cookie)
    r = await request(app.server, "GET", "/api/data/db", null, cookie)
    assert.equal(r.status, 401, "登出后旧 token 应立即失效（服务端已注销 session）")
  } finally { await app.close() }
})

test("两个账号的数据互相不可见", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    const a = cookieFrom(await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })).token
    const b = cookieFrom(await request(app.server, "POST", "/api/login", { email: "b@e.com", password: "p" })).token
    await request(app.server, "PATCH", "/api/data/db", { data: { only: "A" }, version: 0 }, "upup_session=" + a)
    const rb = await request(app.server, "GET", "/api/data/db", null, "upup_session=" + b)
    assert.deepEqual(JSON.parse(rb.body), { data: {}, version: 0 }, "B 不应看到 A 的数据")
    const ra = await request(app.server, "GET", "/api/data/db", null, "upup_session=" + a)
    assert.deepEqual(JSON.parse(ra.body).data, { only: "A" })
  } finally { await app.close() }
})

test("不传 auth 时不注册登录路由（404）", async function (t) {
  const app = createApp({ routes: [], studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    const r = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    assert.equal(r.status, 404)
  } finally { await app.close() }
})
