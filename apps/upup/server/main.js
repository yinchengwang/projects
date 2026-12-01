"use strict"
/**
 * main.js —— 命令行入口
 *
 * 用法：node apps/upup/server/main.js
 * 环境变量：PORT（默认 5173）、HOST（默认 127.0.0.1）、UPUP_DATA_DIR、UPUP_WIKI_PORT 等，见 config.js
 */

const fs = require("node:fs")
const path = require("node:path")

const { createApp } = require("./app.js")

/** 按配置创建 auth 实例（建号与正常启动共用）。 */
function createAuthInstance (config) {
  const configModule = require("./config.js")
  const secret = configModule.ensureSessionSecret(config)
  return require("./auth.js").createAuth(path.join(config.dataDir, "auth.db"), secret)
}

/**
 * `--create-user <email> <password>` 建号。返回 true 表示已处理，主流程应立即 return。
 * @param {string[]} args process.argv.slice(2)
 */
function runCreateUser (args) {
  if (args[0] !== "--create-user") return false
  // .env 必须先加载：UPUP_DATA_DIR / UPUP_SESSION_SECRET 可能写在里面。
  loadDotEnv()
  const email = String(args[1] || "").trim()
  const password = String(args[2] || "")
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    throw new Error("邮箱格式不合法，用法：node apps/upup/server/main.js --create-user <邮箱> <密码>")
  }
  if (!password.trim()) {
    throw new Error("密码不能为空，用法：node apps/upup/server/main.js --create-user <邮箱> <密码>")
  }
  const configModule = require("./config.js")
  const config = configModule.loadConfig()
  const auth = createAuthInstance(config)
  try {
    auth.createUser(email, password)
  } catch (err) {
    if ((err && err.code === "SQLITE_CONSTRAINT_UNIQUE") || err.errcode === 2067 ||
        (err && /UNIQUE constraint failed: users\.email/.test(String(err.message)))) {
      throw new Error("用户已存在：" + email)
    }
    throw err
  }
  console.log("已创建用户：" + email)
  return true
}

/**
 * 读取 .env 文件，把键塞进 process.env。已存在的环境变量优先。
 * @param {string} [file] 默认读 apps/upup/.env
 * @returns {object} 读到的键值对
 */
function loadDotEnv (file) {
  const target = file || path.join(__dirname, "..", ".env")
  let text
  try {
    text = fs.readFileSync(target, "utf8")
  } catch (err) {
    return {}
  }
  const loaded = {}
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (line === "" || line.charAt(0) === "#") continue
    const eq = line.indexOf("=")
    if (eq === -1) continue
    const key = line.slice(0, eq).trim()
    if (key === "") continue
    let value = line.slice(eq + 1).trim()
    if (value.length >= 2 && value.charAt(0) === '"' && value.charAt(value.length - 1) === '"') {
      value = value.slice(1, -1)
    }
    loaded[key] = value
    if (process.env[key] === undefined) process.env[key] = value
  }
  return loaded
}

/**
 * 决定数据库文件路径。
 *
 * 抽成纯函数是为了能直接测「决策对不对」—— 之前这段逻辑只写在
 * main() 里，测试只能把源码抄一遍再断言抄对了的副本，对 main.js
 * 零覆盖。
 *
 * 优先级：
 *   1. env.GAMES_DB_PATH —— 启动器（launch.js）注入的安装目录路径
 *   2. 开发期默认路径 apps/upup/data/games.db
 *
 * **不修改传入的 env** —— 调用方自己决定要不要把结果写回 process.env。
 *
 * @param {object} [env] 环境变量对象；不传则取 process.env
 * @returns {string} 数据库文件绝对路径
 */
function resolveDbPath (env) {
  const e = env || process.env
  const fromEnv = e.GAMES_DB_PATH
  if (fromEnv) return String(fromEnv)
  const { defaultDbPath } = require("./games-db.js")
  return defaultDbPath()
}

function main () {
  // 建号分支必须在任何服务启动逻辑（含 wiki 子进程与信号处理器）之前 return。
  // .env 已在 runCreateUser 内加载；正常启动时在这里加载一次。
  if (runCreateUser(process.argv.slice(2))) return
  loadDotEnv()
  const config = require("./config.js").loadConfig()
  if (config.trustProxy) {
    console.warn("[upup] 已启用 UPUP_TRUST_PROXY：Secure cookie 依赖反向代理设置 X-Forwarded-Proto: https，" +
      "请确保只有可信代理能访问本服务，否则客户端可伪造该头（详见 deploy/README.md）")
  }
  // 把本地随机 sessionSecret 持久化，保证重启后会话不失效（生产走环境变量）。
  const auth = createAuthInstance(config)
  // 数据库目录：安装后指向安装目录，开发时在 apps/upup/data/
  process.env.GAMES_DB_PATH = resolveDbPath(process.env)
  // wiki 子进程：与主服务同生命周期；UPUP_WIKI_PYTHON 指向带依赖的解释器（本机 py -3.12）
  const { startWikiProcess } = require("./wiki-process.js")
  const wikiState = { port: config.wikiPort, ready: false, error: null, stop: async () => {} }
  startWikiProcess({ port: config.wikiPort, waitMs: config.wikiWaitMs }).then(function (result) {
    wikiState.ready = !result.error
    wikiState.error = result.error
    wikiState.stop = result.stop
    if (result.error) console.warn("[upup] " + result.error)
  }).catch(function (err) {
    // startWikiProcess 内部已经吞掉大部分异常；这里兜住意外 rejection，保持 ready=false。
    wikiState.ready = false
    wikiState.error = String(err && err.message || err)
    console.warn("[upup] wiki 子进程启动失败：" + wikiState.error)
  })

  const app = createApp({ config: config, wikiState: wikiState, auth: auth })
  // 信号处理器：退出前关闭 HTTP 服务、DB 与 wiki 子进程，避免 Python 变孤儿。
  let shuttingDown = false
  const shutdown = function (signal) {
    if (shuttingDown) return
    shuttingDown = true
    console.log("收到 " + signal + "，正在关闭服务…")
    Promise.resolve()
      .then(function () { return wikiState.stop() })
      .then(function () { return app.close() })
      .catch(function (err) { console.error("关服出错：" + (err && err.message || err)) })
      .then(function () { process.exit(0) })
  }
  process.on("SIGINT", function () { shutdown("SIGINT") })
  process.on("SIGTERM", function () { shutdown("SIGTERM") })

  app.listen(config.port, config.host).then(function (p) {
    console.log("upup 已启动：http://" + config.host + ":" + p)
  }).catch(function (err) {
    const code = err && err.code ? err.code : "未知错误"
    if (code === "EADDRINUSE") {
      console.error("启动失败：端口 " + config.port + " 已被占用（EADDRINUSE），请换一个端口")
    } else {
      console.error("启动失败：无法监听端口 " + config.port + "（" + code + "）")
    }
    process.exit(1)
  })
}

if (require.main === module) {
  try {
    main()
  } catch (err) {
    console.error((err && err.message) || "启动失败")
    process.exitCode = 1
  }
}

module.exports = { main: main, loadDotEnv: loadDotEnv, resolveDbPath: resolveDbPath, runCreateUser: runCreateUser, createAuthInstance: createAuthInstance }
