"use strict"
/**
 * main.js —— 命令行入口
 *
 * 用法：node apps/web/server/main.js
 * 环境变量：PORT（默认 5173）
 */

const fs = require("node:fs")
const path = require("node:path")

const { createApp } = require("./app.js")

/**
 * 读取 .env 文件，把键塞进 process.env。已存在的环境变量优先。
 * @param {string} [file] 默认读 apps/web/.env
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
 *   2. 开发期默认路径 apps/web/data/games.db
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
  loadDotEnv()
  const port = Number(process.env.PORT || 5173)
  // 数据库目录：安装后指向安装目录，开发时在 apps/web/data/
  process.env.GAMES_DB_PATH = resolveDbPath(process.env)
  // wiki 子进程：与主服务同生命周期；UPUP_WIKI_PYTHON 指向带依赖的解释器（本机 py -3.12）
  const { startWikiProcess } = require("./wiki-process.js")
  const wikiState = { port: Number(process.env.UPUP_WIKI_PORT) || 18000, ready: false, error: null, stop: async () => {} }
  startWikiProcess({ port: wikiState.port }).then(function (result) {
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

  const app = createApp({ wikiState: wikiState })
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

  app.listen(port).then(function (p) {
    console.log("应用已启动：http://127.0.0.1:" + p)
  }).catch(function (err) {
    const code = err && err.code ? err.code : "未知错误"
    if (code === "EADDRINUSE") {
      console.error("启动失败：端口 " + port + " 已被占用（EADDRINUSE），请换一个端口")
    } else {
      console.error("启动失败：无法监听端口 " + port + "（" + code + "）")
    }
    process.exit(1)
  })
}

if (require.main === module) {
  main()
}

module.exports = { main: main, loadDotEnv: loadDotEnv, resolveDbPath: resolveDbPath }
