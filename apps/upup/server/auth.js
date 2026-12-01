"use strict"
/**
 * auth.js —— 账号与 session
 *
 * 密码用 scrypt + 每用户随机 salt；session 只存 token 的哈希（HMAC-SHA256，
 * 绑定 sessionSecret），数据库泄露也无法反推明文 token。
 * 用户身份只从 cookie 解析出的 token 推导，写入 req.userId，绝不信任客户端传的 user_id。
 */
const crypto = require("node:crypto")
const fs = require("node:fs")
const path = require("node:path")
const { DatabaseSync } = require("node:sqlite")

const SESSION_COOKIE = "upup_session"
const SESSION_TTL_MS = 30 * 86400000

function createAuth (dbPath, secret) {
  fs.mkdirSync(path.dirname(dbPath), { recursive: true })
  const db = new DatabaseSync(dbPath)
  db.exec(`
    CREATE TABLE IF NOT EXISTS users (
      id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
      token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires_at INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS user_buckets (
      user_id INTEGER NOT NULL, bucket TEXT NOT NULL, data_json TEXT NOT NULL,
      version INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
      PRIMARY KEY (user_id, bucket)
    );
  `)

  const key = secret
  if (!key) throw new Error("创建 auth 必须提供 session secret（UPUP_SESSION_SECRET）")

  function hashPassword (password, salt) {
    return crypto.scryptSync(String(password), salt, 32).toString("hex")
  }

  /** 恒定时间比较，避免时序侧信道。 */
  function safeEqualHex (a, b) {
    const left = Buffer.from(String(a || ""), "hex")
    const right = Buffer.from(String(b || ""), "hex")
    if (left.length !== right.length) return false
    return crypto.timingSafeEqual(left, right)
  }

  function tokenHash (token) {
    return crypto.createHmac("sha256", key).update(String(token)).digest("hex")
  }

  function createUser (email, password) {
    const salt = crypto.randomBytes(16).toString("hex")
    db.prepare("INSERT INTO users (email,password_hash,salt,created_at) VALUES (?,?,?,?)")
      .run(String(email), hashPassword(password, salt), salt, new Date().toISOString())
  }

  // 邮箱不存在时也做一次等成本 scrypt，避免用响应时间差枚举用户。
  const DUMMY_SALT = "upup-dummy-salt-for-constant-time"
  const DUMMY_HASH = hashPassword("dummy-password", DUMMY_SALT)

  function login (email, password) {
    const row = db.prepare("SELECT * FROM users WHERE email=?").get(String(email))
    if (!row) {
      hashPassword(String(password), DUMMY_SALT)
      return null
    }
    if (!safeEqualHex(hashPassword(password, row.salt), row.password_hash)) return null
    const token = crypto.randomBytes(32).toString("hex")
    db.prepare("INSERT INTO sessions (token_hash,user_id,expires_at) VALUES (?,?,?)")
      .run(tokenHash(token), row.id, Date.now() + SESSION_TTL_MS)
    return token
  }

  function getUserId (token) {
    if (!token) return null
    const row = db.prepare("SELECT user_id,expires_at FROM sessions WHERE token_hash=?")
      .get(tokenHash(token))
    if (!row || row.expires_at < Date.now()) return null
    return row.user_id
  }

  /** 注销 session：删掉服务端记录，token 立刻失效（不只是清客户端 cookie）。 */
  function logout (token) {
    if (!token) return false
    const info = db.prepare("DELETE FROM sessions WHERE token_hash=?").run(tokenHash(token))
    return !!(info && info.changes)
  }

  /** 从 Cookie 头里取当前 session token。 */
  function tokenFromRequest (req) {
    const cookies = parseCookies(req && req.headers && req.headers.cookie)
    return cookies[SESSION_COOKIE] || null
  }

  function middleware (req, res, next) {
    req.userId = getUserId(tokenFromRequest(req)) || null
    if (typeof next === "function") next()
    return req.userId
  }

  return { createUser, login, logout, getUserId, tokenFromRequest, middleware, db, SESSION_COOKIE }
}

/** 解析 Cookie 头为对象；同名取最后一个，值不做 URL 解码（token 为 hex）。 */
function parseCookies (header) {
  const out = Object.create(null)
  String(header || "").split(";").forEach(function (part) {
    const i = part.indexOf("=")
    if (i > 0) out[part.slice(0, i).trim()] = part.slice(i + 1).trim()
  })
  return out
}

module.exports = { createAuth, parseCookies, SESSION_COOKIE }
