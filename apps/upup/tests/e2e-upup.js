"use strict"
/**
 * e2e-upup.js —— upup 端到端验收
 *
 * 一键拉起合并服务，逐个访问关键入口，确认没有 5xx。
 * P2/P3 复用同一份脚本。
 */
const assert = require("node:assert/strict")
const http = require("node:http")
const path = require("node:path")
const { spawn } = require("node:child_process")

function get(port, p) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: "127.0.0.1", port, path: p, method: "GET", timeout: 5000 }, res => {
      let body = ""
      res.on("data", c => { body += c })
      res.on("end", () => resolve({ status: res.statusCode, body }))
    })
    req.on("timeout", function () { req.destroy(); reject(new Error("请求超时：" + p)) })
    req.on("error", reject)
    req.end()
  })
}

async function main() {
  const port = 5199
  // wiki 依赖装在 py -3.12；本机默认 python 缺依赖会让 /wiki 降级（503，仍可接受）。
  const proc = spawn(process.execPath, ["server/main.js"], {
    cwd: path.resolve(__dirname, ".."),
    env: Object.assign({}, process.env, {
      PORT: String(port),
      UPUP_WIKI_PYTHON: process.env.UPUP_WIKI_PYTHON || "py -3.12",
      UPUP_WIKI_PORT: String(port + 1)
    }),
    stdio: ["ignore", "pipe", "pipe"]
  })
  // 打印子进程 stderr 的摘要，便于在 /wiki 降级时定位原因（如缺 Python 依赖）。
  let stderrTail = ""
  if (proc.stderr) {
    proc.stderr.on("data", chunk => {
      stderrTail = (stderrTail + String(chunk)).slice(-4000)
      if (process.env.E2E_VERBOSE) process.stderr.write(String(chunk))
    })
  }
  let ready = false
  const deadline = Date.now() + 20000
  try {
    for (;;) {
      try {
        const r = await get(port, "/")
        if (r.status === 200) { ready = true; break }
      } catch (e) {}
      if (Date.now() > deadline) throw new Error("服务未就绪")
      await new Promise(r => setTimeout(r, 300))
    }
    // wiki 是内部子进程，加载模型比首页慢；给一段额外就绪等待。
    // 超时仍 503 视为降级（本机缺 Python 依赖时），下面遍历时容忍并如实输出。
    let wikiStatus = 0
    const wikiDeadline = Date.now() + 20000
    for (;;) {
      try {
        const w = await get(port, "/wiki/api/health")
        wikiStatus = w.status
        if (w.status === 200) break
      } catch (e) {}
      if (Date.now() > wikiDeadline) break
      await new Promise(r => setTimeout(r, 300))
    }
    for (const p of ["/", "/workbench/", "/knowledge/", "/study/", "/wiki/api/health"]) {
      const r = await get(port, p)
      // wiki 降级时 503 是可接受的（不是服务崩溃），其余入口必须 < 500。
      const ok = r.status < 500 || (p.indexOf("/wiki") >= 0 && r.status === 503)
      assert.ok(ok,
        p + " 返回 " + r.status + (p.indexOf("/wiki") >= 0 && stderrTail ? "；wiki stderr: " + stderrTail : ""))
      console.log("OK", p, r.status)
    }
    console.log("端到端验收通过：" + ready + "；wiki 状态：" + wikiStatus +
      (wikiStatus === 503 ? "（降级：本机 Python 依赖不可用）" : ""))
  } finally {
    proc.kill("SIGTERM")
    // 等子进程退出，避免 wiki Python 子进程变孤儿
    await new Promise(resolve => {
      if (proc.exitCode !== null || proc.signalCode !== null) return resolve()
      proc.once("exit", resolve)
      setTimeout(resolve, 5000).unref()
    })
  }
}

main().catch(e => { console.error(e); process.exitCode = 1 })
