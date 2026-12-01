"use strict"
/**
 * 登录安全测试：限速锁定、会话身份接口、邮箱枚举等成本。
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-sec-"))
  if (t && typeof t.after === "function") {
    t.after(function () {
      try { fs.rmSync(dir, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 }) } catch (e) {}
    })
  }
  const auth = createAuth(path.join(dir, "auth.db"), "s")
  auth.createUser("a@e.com", "p")
  return auth
}

function request (server, method, p, body, cookie, headers) {
  return new Promise(function (resolve, reject) {
    const addr = server.address()
    const h = Object.assign({}, headers || {})
    if (body) h["content-type"] = "application/json"
    if (cookie) h.cookie = cookie
    const payload = body ? JSON.stringify(body) : null
    if (payload) h["content-length"] = Buffer.byteLength(payload)
    const req = http.request({ host: "127.0.0.1", port: addr.port, method, path: p, headers: h }, function (res) {
      let text = ""
      res.on("data", function (c) { text += c })
      res.on("end", function () { resolve({ status: res.statusCode, body: text, headers: res.headers }) })
    })
    req.on("error", reject)
    if (payload) req.write(payload)
    req.end()
  })
}

test("登录失败 5 次后锁定 60 秒（按 IP+邮箱），正确密码仍被拒", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    const statuses = []
    for (let i = 0; i < 5; i += 1) {
      const r = await request(app.server, "POST", "/api/login",
        { email: "a@e.com", password: "wrong" })
      statuses.push(r.status)
    }
    assert.deepEqual(statuses, [401, 401, 401, 401, 429], "第 5 次失败应锁定")
    const locked = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    assert.equal(locked.status, 429, "锁定期内正确密码也应被拒")
    assert.ok(/秒后再试/.test(JSON.parse(locked.body).error))

    // 不同邮箱不受同一计数影响
    const other = await request(app.server, "POST", "/api/login", { email: "b@e.com", password: "p" })
    assert.equal(other.status, 401, "另一邮箱应独立计数（用户不存在仍是 401）")
  } finally { await app.close() }
})

test("登录成功后清除失败计数", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "wrong" })
    const ok = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    assert.equal(ok.status, 200)
    const after = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    assert.equal(after.status, 200, "计数已清零，继续登录不受影响")
  } finally { await app.close() }
})

test("未启用 trustProxy 时伪造 XFF 不影响限速计数（按真实 socket IP）", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    // 每次换一个伪造 XFF，但真实来源 IP 相同 → 失败计数应按真实 IP 累加，第 5 次锁定。
    const statuses = []
    for (let i = 0; i < 5; i += 1) {
      const r = await request(app.server, "POST", "/api/login",
        { email: "a@e.com", password: "wrong" }, null, { "x-forwarded-for": "1.2.3." + i })
      statuses.push(r.status)
    }
    assert.deepEqual(statuses, [401, 401, 401, 401, 429],
      "伪造 XFF 不能拆散同一真实 IP 的失败计数")
  } finally { await app.close() }
})

test("GET /api/session 返回当前 userId，未登录为 null", async function (t) {
  const auth = makeAuth(t)
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    let r = await request(app.server, "GET", "/api/session")
    assert.equal(r.status, 200)
    assert.equal(JSON.parse(r.body).userId, null)
    const login = await request(app.server, "POST", "/api/login", { email: "a@e.com", password: "p" })
    const raw = login.headers["set-cookie"]
    const token = /upup_session=([^;]*)/.exec(Array.isArray(raw) ? raw[0] : String(raw))[1]
    r = await request(app.server, "GET", "/api/session", null, "upup_session=" + token)
    const uid = JSON.parse(r.body).userId
    assert.ok(uid > 0)
    assert.equal(uid, auth.getUserId(token))
  } finally { await app.close() }
})

test("邮箱不存在也走一次等成本 scrypt（时序差防护）", function (t) {
  const auth = makeAuth(t)
  const passwords = ["x", "y", "z"]
  const times = passwords.map(function (p) {
    const start = process.hrtime.bigint()
    auth.login("nobody-" + p + "@e.com", p)   // 用户不存在
    return Number(process.hrtime.bigint() - start) / 1e6
  })
  // 三次都要耗时（scrypt 默认 N=16384，通常 >5ms），不能是「查不到就秒回」。
  assert.ok(times.every(function (ms) { return ms > 1 }), "不存在邮箱应做等成本哈希，实际耗时：" + times.join(","))
})
