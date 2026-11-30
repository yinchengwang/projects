"use strict"
/**
 * config.js —— 环境变量配置层
 *
 * 把散落在 main.js 里的 env 读取集中到一处，纯函数、可测试。
 * loadConfig(env) 不修改传入的 env。
 */
const path = require("node:path")
const crypto = require("node:crypto")
const fs = require("node:fs")

/** wiki 子进程就绪等待默认值（慢机器加载 FastAPI + 索引可能需要更久）。 */
const DEFAULT_WIKI_WAIT_MS = 25000
/** 本地 session 密钥文件名（落在 dataDir 下，权限 600）。 */
const SESSION_SECRET_FILE = "session-secret"

/**
 * 解析 sessionSecret：环境变量优先；否则复用 dataDir/session-secret，均没有才生成随机值。
 * 只读文件，不写 —— 落盘由 ensureSessionSecret 在启动时完成，保持 loadConfig 可安全用于测试。
 */
function resolveSessionSecret (env, dataDir) {
  const e = env || process.env
  if (e.UPUP_SESSION_SECRET) return e.UPUP_SESSION_SECRET
  const dir = dataDir || path.resolve(e.UPUP_DATA_DIR || path.resolve(__dirname, "..", "data"))
  try {
    const saved = fs.readFileSync(path.join(dir, SESSION_SECRET_FILE), "utf8").trim()
    if (saved) return saved
  } catch (err) {}
  return crypto.randomBytes(32).toString("hex")
}

/**
 * 启动时把本地随机 sessionSecret 持久化到 dataDir/session-secret，保证重启后会话不失效。
 * 生产环境显式配置 UPUP_SESSION_SECRET 时不落盘（环境变量即唯一真相源）。
 * @returns {string} 实际使用的 secret
 */
function ensureSessionSecret (config, env) {
  const e = env || process.env
  if (e.UPUP_SESSION_SECRET) return e.UPUP_SESSION_SECRET
  fs.mkdirSync(config.dataDir, { recursive: true })
  const file = path.join(config.dataDir, SESSION_SECRET_FILE)
  let secret = config.sessionSecret
  try {
    const saved = fs.readFileSync(file, "utf8").trim()
    if (saved) {
      // 兼容旧文件可能遗留的宽松权限（如 0644），每次启动都收紧到 600。
      try { fs.chmodSync(file, 0o600) } catch (err) {}
      return saved
    }
  } catch (err) {}
  try {
    // wx 保证并发启动时只有一个进程写入；其他进程拿到 EEXIST 后读已存在文件。
    fs.writeFileSync(file, secret, { mode: 0o600, flag: "wx" })
  } catch (err) {
    if (err && err.code === "EEXIST") {
      const saved = fs.readFileSync(file, "utf8").trim()
      if (saved) secret = saved
    } else {
      throw err
    }
  }
  try { fs.chmodSync(file, 0o600) } catch (err) {}
  return secret
}

function loadConfig (env) {
  const e = env || process.env
  const port = Number(e.PORT || 5173)
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("PORT 必须是 1-65535 的整数")
  }
  const wikiPort = Number(e.UPUP_WIKI_PORT || 18000)
  if (!Number.isInteger(wikiPort) || wikiPort < 1 || wikiPort > 65535) {
    throw new Error("UPUP_WIKI_PORT 必须是 1-65535 的整数")
  }
  // 慢机器可显式调大就绪等待，避免被误判为依赖缺失；默认值见 DEFAULT_WIKI_WAIT_MS。
  const wikiWaitMs = Number(e.UPUP_WIKI_WAIT_MS || DEFAULT_WIKI_WAIT_MS)
  if (!Number.isInteger(wikiWaitMs) || wikiWaitMs < 1000) {
    throw new Error("UPUP_WIKI_WAIT_MS 必须是 >=1000 的整数毫秒数")
  }
  return {
    host: e.HOST || "127.0.0.1",
    port: port,
    dataDir: path.resolve(e.UPUP_DATA_DIR || path.resolve(__dirname, "..", "data")),
    wikiPort: wikiPort,
    wikiWaitMs: wikiWaitMs,
    // trustProxy 预留给 P3 的反向代理场景；sessionSecret 本地随机值会在启动时
    // 由 ensureSessionSecret 持久化到 dataDir/session-secret，生产用 UPUP_SESSION_SECRET 环境变量。
    trustProxy: e.UPUP_TRUST_PROXY === "1",
    sessionSecret: resolveSessionSecret(e)
  }
}

module.exports = { loadConfig, ensureSessionSecret, DEFAULT_WIKI_WAIT_MS, SESSION_SECRET_FILE }
