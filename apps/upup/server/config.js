"use strict"
/**
 * config.js —— 环境变量配置层
 *
 * 把散落在 main.js 里的 env 读取集中到一处，纯函数、可测试。
 * loadConfig(env) 不修改传入的 env。
 */
const path = require("node:path")
const crypto = require("node:crypto")

/** wiki 子进程就绪等待默认值（慢机器加载 FastAPI + 索引可能需要更久）。 */
const DEFAULT_WIKI_WAIT_MS = 25000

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
    // trustProxy / sessionSecret 预留给 P3（鉴权与反向代理场景），当前不参与运行。
    trustProxy: e.UPUP_TRUST_PROXY === "1",
    sessionSecret: e.UPUP_SESSION_SECRET || crypto.randomBytes(32).toString("hex")
  }
}

module.exports = { loadConfig, DEFAULT_WIKI_WAIT_MS }
