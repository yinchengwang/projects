"use strict"
const { spawn } = require("node:child_process")
const http = require("node:http")
const path = require("node:path")

const WIKI_ROOT = path.resolve(__dirname, "..", "wiki")

function probeHealth(port, timeoutMs) {
  return new Promise(function (resolve) {
    const req = http.request(
      { host: "127.0.0.1", port: port, path: "/api/health", method: "GET", timeout: timeoutMs },
      function (res) { res.resume(); resolve(res.statusCode === 200) }
    )
    req.on("timeout", function () { req.destroy(); resolve(false) })
    req.on("error", function () { resolve(false) })
    req.end()
  })
}

/**
 * 拉起 wiki 的 Python 子进程并等待就绪。
 * @param {{port?: number, python?: string, spawnFn?: Function, waitMs?: number}} opts
 * @returns {Promise<{port: number, child: object, stop: Function, error: string|null}>}
 */
async function startWikiProcess(opts) {
  const options = opts || {}
  const port = Number(options.port) || 18000
  const python = options.python || process.env.UPUP_WIKI_PYTHON || "python"
  // UPUP_WIKI_PYTHON 可能是带参数的命令（本机 "py -3.12"），Node spawn 不会拆分，
  // 这里手动拆成可执行文件 + 前缀参数；纯路径（含空格用引号包裹）也能工作。
  const pythonParts = String(python).trim().split(/\s+/).filter(Boolean)
  const pythonCmd = pythonParts.shift() || "python"
  const spawnFn = options.spawnFn || spawn
  let child
  try {
    child = spawnFn(pythonCmd, pythonParts.concat(["-m", "server.main"]), {
      cwd: WIKI_ROOT,
      env: Object.assign({}, process.env, { PORT: String(port) }),
      stdio: ["ignore", "pipe", "pipe"]
    })
  } catch (e) {
    return { port: port, child: null, stop: async () => {}, error: String(e && e.message || e) }
  }
  // spawn 启动失败（如命令不存在）是异步 'error' 事件，没有监听器会让整个进程崩掉。
  // 记录到闭包里，就绪轮询结束时一并反馈；假子进程（测试）没有 on 方法时跳过。
  let spawnError = null
  if (typeof child.on === "function") {
    child.on("error", function (err) { spawnError = err })
  }
  child.stdout.on("data", d => process.stdout.write("[wiki] " + d))
  child.stderr.on("data", d => process.stderr.write("[wiki] " + d))
  const deadline = Date.now() + (options.waitMs === undefined || options.waitMs === null ? 15000 : Number(options.waitMs))
  while (Date.now() < deadline) {
    if (spawnError) break
    if (await probeHealth(port, 1000)) {
      return {
        port: port, child: child,
        stop: () => new Promise(resolve => {
          child.once("exit", resolve)
          child.kill("SIGTERM")
          setTimeout(() => child.kill("SIGKILL"), 3000).unref()
        }),
        error: null
      }
    }
    await new Promise(r => setTimeout(r, 300))
  }
  child.kill("SIGTERM")
  return { port: port, child: child, stop: async () => { child.kill("SIGKILL") },
    error: spawnError ? String(spawnError.message || spawnError) : "Wiki 服务未在 15 秒内就绪（可能未安装 Python 依赖）" }
}

module.exports = { startWikiProcess, probeHealth, WIKI_ROOT }
