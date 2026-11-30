"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const http = require("node:http")
const { createAuth } = require("../../server/auth.js")
const { createApp } = require("../../server/app.js")

function makeAuth () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-data-"))
  const auth = createAuth(path.join(dir, "auth.db"), "s")
  auth.createUser("a@e.com", "p")
  auth.createUser("b@e.com", "p")
  return auth
}

function request (server, method, p, body, cookie) {
  return new Promise(function (resolve, reject) {
    const addr = server.address()
    const headers = {}
    if (body) headers["content-type"] = "application/json"
    if (cookie) headers.cookie = cookie
    const payload = body ? JSON.stringify(body) : null
    if (payload) headers["content-length"] = Buffer.byteLength(payload)
    const req = http.request({ host: "127.0.0.1", port: addr.port, method, path: p, headers }, function (res) {
      let text = ""
      res.on("data", function (c) { text += c })
      res.on("end", function () { resolve({ status: res.statusCode, body: text }) })
    })
    req.on("error", reject)
    if (payload) req.write(payload)
    req.end()
  })
}

test("两个用户的 bucket 数据互不可见", () => {
  const auth = makeAuth()
  const db = auth.db
  const a = auth.getUserId(auth.login("a@e.com", "p"))
  const b = auth.getUserId(auth.login("b@e.com", "p"))
  db.prepare("INSERT INTO user_buckets (user_id,bucket,data_json,version,updated_at) VALUES (?,?,?,?,?)")
    .run(a, "db", JSON.stringify({ todos: [1] }), 1, "now")
  assert.equal(db.prepare("SELECT data_json FROM user_buckets WHERE user_id=? AND bucket=?").get(b, "db"), undefined)
  assert.deepEqual(JSON.parse(db.prepare("SELECT data_json FROM user_buckets WHERE user_id=? AND bucket=?").get(a, "db").data_json), { todos: [1] })
})

test("GET /api/data/:bucket 匿名 401，带 cookie 返回该用户数据", async function () {
  const auth = makeAuth()
  const token = auth.login("a@e.com", "p")
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    let r = await request(app.server, "GET", "/api/data/db")
    assert.equal(r.status, 401)
    r = await request(app.server, "GET", "/api/data/db", null, "upup_session=" + token)
    assert.equal(r.status, 200)
    assert.deepEqual(JSON.parse(r.body), { data: {}, version: 0 })
  } finally { await app.close() }
})

test("PATCH 写数据 + version 乐观锁：冲突 409，成功 version+1", async function () {
  const auth = makeAuth()
  const token = auth.login("a@e.com", "p")
  const cookie = "upup_session=" + token
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    let r = await request(app.server, "PATCH", "/api/data/db", { data: { todos: [1] }, version: 0 }, cookie)
    assert.equal(r.status, 200)
    assert.equal(JSON.parse(r.body).version, 1)
    r = await request(app.server, "GET", "/api/data/db", null, cookie)
    assert.deepEqual(JSON.parse(r.body).data, { todos: [1] })
    r = await request(app.server, "PATCH", "/api/data/db", { data: { todos: [2] }, version: 0 }, cookie)
    assert.equal(r.status, 409)
    r = await request(app.server, "PATCH", "/api/data/db", { data: { todos: [2] }, version: 1 }, cookie)
    assert.equal(r.status, 200)
    assert.equal(JSON.parse(r.body).version, 2)
  } finally { await app.close() }
})

test("PATCH 忽略客户端伪造的 user_id：数据只进当前会话用户", async function () {
  const auth = makeAuth()
  const tokenA = auth.login("a@e.com", "p")
  const bId = auth.getUserId(auth.login("b@e.com", "p"))
  const app = createApp({ routes: [], auth: auth, studyDbPath: ":memory:" })
  await app.listen(0)
  try {
    const r = await request(app.server, "PATCH", "/api/data/db",
      { data: { evil: true }, version: 0, user_id: bId }, "upup_session=" + tokenA)
    assert.equal(r.status, 200)
    const aId = auth.getUserId(tokenA)
    assert.ok(auth.db.prepare("SELECT 1 FROM user_buckets WHERE user_id=? AND bucket=?").get(aId, "db"))
    assert.equal(auth.db.prepare("SELECT 1 FROM user_buckets WHERE user_id=? AND bucket=?").get(bId, "db"), undefined)
  } finally { await app.close() }
})
