"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { createAuth, parseCookies } = require("../../server/auth.js")

function tempAuth () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-auth-"))
  return createAuth(path.join(dir, "auth.db"), "test-secret")
}

test("建号、登录、session 查询", () => {
  const auth = tempAuth()
  auth.createUser("a@example.com", "password123")
  assert.equal(auth.login("a@example.com", "wrong"), null)
  const token = auth.login("a@example.com", "password123")
  assert.ok(token)
  assert.ok(auth.getUserId(token) > 0)
  assert.equal(auth.getUserId("bad-token"), null)
  assert.equal(auth.getUserId(null), null)
})

test("密码以 scrypt + salt 存储，不明文；不同用户 salt 不同", () => {
  const auth = tempAuth()
  auth.createUser("a@example.com", "same-password")
  auth.createUser("b@example.com", "same-password")
  const rows = auth.db.prepare("SELECT salt, password_hash FROM users").all()
  assert.equal(rows.length, 2)
  assert.notEqual(rows[0].salt, rows[1].salt)
  assert.notEqual(rows[0].password_hash, rows[1].password_hash)
  assert.ok(!rows[0].password_hash.includes("same-password"))
})

test("session 只存 token 哈希，数据库里查不到明文 token", () => {
  const auth = tempAuth()
  auth.createUser("a@example.com", "p")
  const token = auth.login("a@example.com", "p")
  const row = auth.db.prepare("SELECT token_hash FROM sessions").get()
  assert.notEqual(row.token_hash, token)
  assert.ok(!row.token_hash.includes(token))
})

test("换 secret 后旧 token 失效", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-auth-secret-"))
  const dbPath = path.join(dir, "auth.db")
  const auth = createAuth(dbPath, "secret-a")
  auth.createUser("a@example.com", "p")
  const token = auth.login("a@example.com", "p")
  assert.ok(auth.getUserId(token))
  const other = createAuth(dbPath, "secret-b")
  assert.equal(other.getUserId(token), null)
})

test("middleware 从 cookie 取 userId；无 cookie 为 null；req.userId 不信任客户端传值", () => {
  const auth = tempAuth()
  auth.createUser("a@example.com", "p")
  const token = auth.login("a@example.com", "p")
  function req (cookie, injectedUserId) {
    return { headers: cookie ? { cookie } : {}, userId: injectedUserId }
  }
  const r1 = req("other=1; upup_session=" + token, 999)
  auth.middleware(r1, {}, () => {})
  const uid = auth.getUserId(token)
  assert.strictEqual(r1.userId, uid)
  const r2 = req(null, 999)
  auth.middleware(r2, {}, () => {})
  assert.strictEqual(r2.userId, null, "middleware 应覆盖客户端伪造的 userId")
})

test("缺少 secret 直接抛错，不使用公开默认值", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-auth-nosecret-"))
  assert.throws(() => createAuth(path.join(dir, "auth.db"), ""), /secret/i)
  assert.throws(() => createAuth(path.join(dir, "auth.db"), undefined), /secret/i)
})

test("user_buckets 表已建好（供 Task 10 数据 API 使用）", () => {
  const auth = tempAuth()
  const cols = auth.db.prepare("PRAGMA table_info(user_buckets)").all().map((r) => r.name)
  assert.ok(cols.includes("user_id"))
  assert.ok(cols.includes("bucket"))
  assert.ok(cols.includes("data_json"))
  assert.ok(cols.includes("version"))
})

test("parseCookies 解析常规 Cookie 头；原型属性名不构成污染", () => {
  const normal = parseCookies("a=1; b=2; a=3")
  assert.equal(normal.a, "3")
  assert.equal(normal.b, "2")
  assert.equal(parseCookies(undefined)["anything"], undefined)
  const cookies = parseCookies("__proto__=evil")
  assert.equal(Object.getPrototypeOf(cookies), null)
  assert.equal(cookies["__proto__"], "evil")
  assert.equal({}.evil, undefined, "普通对象不应被污染")
})
