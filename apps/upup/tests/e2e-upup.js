"use strict"
/**
 * e2e-upup.js —— upup 端到端验收
 *
 * 一键拉起合并服务，逐个访问关键入口，确认全部真正可用（无 5xx、wiki 必须 200）。
 * P2/P3 复用同一份脚本。
 */
const assert = require("node:assert/strict")
const http = require("node:http")
const net = require("node:net")
const path = require("node:path")
const { spawn } = require("node:child_process")

const PORT = 5199
const WIKI_PORT = PORT + 1
const ENTRY_PATTERNS = [
  { path: "/", status: 200, title: "upup" },
  { path: "/workbench/", status: 302, location: "/workbench/pages/dashboard/index" },
  { path: "/knowledge/", status: 302, location: "/knowledge/pages/dashboard/index" },
  { path: "/study/", status: 200 },
  { path: "/wiki/api/health", status: 200 }
]

function get (port, p) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: "127.0.0.1", port, path: p, method: "GET", timeout: 5000 }, res => {
      let body = ""
      res.on("data", c => { body += c })
      res.on("end", () => resolve({ status: res.statusCode, body, headers: res.headers }))
    })
    req.on("timeout", function () { req.destroy(); reject(new Error("请求超时：" + p)) })
    req.on("error", reject)
    req.end()
  })
}

function portFree (port) {
  return new Promise(resolve => {
    const srv = net.createServer()
    srv.once("error", () => resolve(false))
    srv.listen(port, "127.0.0.1", () => srv.close(() => resolve(true)))
  })
}

async function main () {
  // 1) 端口占用检查：避免验到别的进程
  for (const p of [PORT, WIKI_PORT]) {
    if (!(await portFree(p))) throw new Error("端口 " + p + " 已被占用，无法启动验收服务")
  }

  // 2) 拉起服务。wiki 依赖在 py -3.12，显式注入保证 /wiki 真正可用。
  const verbose = process.env.E2E_VERBOSE === "1"
  const proc = spawn(process.execPath, ["server/main.js"], {
    cwd: path.resolve(__dirname, ".."),
    env: Object.assign({}, process.env, {
      PORT: String(PORT),
      UPUP_WIKI_PYTHON: "py -3.12",
      UPUP_WIKI_PORT: String(WIKI_PORT),
      UPUP_WIKI_WAIT_MS: "25000"
    }),
    stdio: ["ignore", "pipe", "pipe"]
  })
  // 消费 stdout/stderr，避免管道写满阻塞；保留尾部用于诊断。
  let logTail = ""
  const collect = function (chunk) {
    logTail = (logTail + String(chunk)).slice(-4000)
    if (verbose) process.stdout.write(String(chunk))
  }
  if (proc.stdout) proc.stdout.on("data", collect)
  if (proc.stderr) proc.stderr.on("data", function (chunk) {
    logTail = (logTail + String(chunk)).slice(-4000)
    if (verbose) process.stderr.write(String(chunk))
  })

  const exited = function () { return proc.exitCode !== null || proc.signalCode !== null }
  const assertAlive = function () {
    assert.ok(!exited(), "服务子进程提前退出（exitCode=" + proc.exitCode + ", signalCode=" + proc.signalCode + "）\n" + logTail)
  }

  try {
    // 3) 首页就绪轮询；期间若子进程退出立即失败。
    const deadline = Date.now() + 20000
    for (;;) {
      assertAlive()
      try {
        const r = await get(PORT, "/")
        if (r.status === 200) break
      } catch (e) {}
      if (Date.now() > deadline) throw new Error("服务未就绪（20 秒）\n" + logTail)
      await new Promise(r => setTimeout(r, 300))
    }

    // 4) wiki 是内部子进程，加载较慢：单独等到 200。超时即失败，不降级放行。
    const wikiDeadline = Date.now() + 30000
    let wikiStatus = 0
    for (;;) {
      assertAlive()
      try {
        const w = await get(PORT, "/wiki/api/health")
        wikiStatus = w.status
        if (w.status === 200) break
      } catch (e) {}
      if (Date.now() > wikiDeadline) {
        throw new Error("/wiki/api/health 未在 30 秒内就绪（最后状态 " + wikiStatus +
          "），wiki 子进程诊断：\n" + logTail)
      }
      await new Promise(r => setTimeout(r, 300))
    }

    // 5) 逐入口严格校验：状态、重定向 Location、首页标题。
    for (const entry of ENTRY_PATTERNS) {
      assertAlive()
      const r = await get(PORT, entry.path)
      assert.strictEqual(r.status, entry.status,
        entry.path + " 期望 " + entry.status + "，实际 " + r.status +
        (entry.path.indexOf("/wiki") >= 0 ? "；wiki 诊断：\n" + logTail : ""))
      if (entry.title) {
        assert.ok(r.body.indexOf("<title>" + entry.title + "</title>") >= 0,
          entry.path + " 首页标题应为 " + entry.title)
      }
      if (entry.location) {
        assert.strictEqual(r.headers.location, entry.location,
          entry.path + " 重定向 Location 错误")
      }
      console.log("OK", entry.path, r.status, entry.location || "")
    }
    console.log("端到端验收完全通过：5/5 入口可用（含 wiki 200）")
  } finally {
    // 6) 可靠清理：SIGTERM → 等待 exit → 超时 SIGKILL 升级 → 再等 exit。
    if (!exited()) proc.kill("SIGTERM")
    const waitExit = function (ms) {
      return new Promise(resolve => {
        if (exited()) return resolve(true)
        const timer = setTimeout(function () {
          proc.removeListener("exit", onExit)
          resolve(false)
        }, ms)
        const onExit = function () { clearTimeout(timer); resolve(true) }
        proc.once("exit", onExit)
      })
    }
    if (!(await waitExit(5000))) {
      proc.kill("SIGKILL")
      if (!(await waitExit(3000))) {
        console.error("警告：子进程未能确认退出")
      }
    }
  }
}

main().catch(e => { console.error("端到端验收失败：", e); process.exitCode = 1 })
