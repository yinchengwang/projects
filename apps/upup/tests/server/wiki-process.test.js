"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const http = require("node:http")
const { startWikiProcess } = require("../../server/wiki-process.js")
const { createApp } = require("../../server/app.js")
const { createWikiProxy } = require("../../server/wiki-proxy.js")

test("spawn 失败时返回 error 且不抛异常", async () => {
  const result = await startWikiProcess({
    port: 18999, waitMs: 0,
    spawnFn: () => { throw new Error("spawn ENOENT") }
  })
  assert.match(result.error, /ENOENT/)
  assert.equal(result.child, null)
})

test("spawn 成功但服务不就绪时轮询后返回中文错误", async () => {
  function fakeChild() {
    return {
      stdout: { on: () => {} },
      stderr: { on: () => {} },
      once: () => {},
      kill: () => {}
    }
  }
  const result = await startWikiProcess({ port: 18998, waitMs: 0, spawnFn: () => fakeChild() })
  assert.match(result.error, /Wiki 服务未在 0 秒内就绪/)
  assert.ok(result.child)
})

/* ------------------------- /wiki 路由与反代 ------------------------- */

function request (server, method, path, body) {
  return new Promise(function (resolve, reject) {
    const addr = server.address()
    const headers = body ? { "content-type": "application/json", "content-length": Buffer.byteLength(body) } : {}
    const req = http.request({ host: "127.0.0.1", port: addr.port, method, path, headers, timeout: 3000 }, function (res) {
      let text = ""
      // 上游中途 destroy socket 时不会触发 end；aborted/error 也要收尾，避免测试挂住。
      const finish = function () { resolve({ status: res.statusCode || 0, headers: res.headers || {}, body: text }) }
      res.on("data", function (c) { text += c })
      res.on("end", finish)
      res.on("aborted", finish)
      res.on("error", finish)
    })
    req.on("timeout", function () { req.destroy(); resolve({ status: 0, headers: {}, body: "" }) })
    req.on("error", function () { resolve({ status: 0, headers: {}, body: "" }) })
    if (body) req.write(body)
    req.end()
  })
}

test("/wiki 无尾斜杠 302 到 /wiki/ 且保留 query", async function () {
  const app = createApp({ routes: [], studyDbPath: ":memory:", wikiState: { port: 18990, ready: true, error: null } })
  await app.listen(0)
  try {
    const r = await request(app.server, "GET", "/wiki?foo=1&bar=2")
    assert.equal(r.status, 302)
    assert.equal(r.headers.location, "/wiki/?foo=1&bar=2")
  } finally { await app.close() }
})

test("/wiki/ 反代：未就绪返回 503 JSON，就绪转发到上游", async function () {
  // 假上游：记录请求路径；POST 回显收到的 body。
  let last = null
  const upstream = http.createServer(function (req, res) {
    let body = ""
    req.on("data", function (c) { body += c })
    req.on("end", function () {
      last = { url: req.url, method: req.method, body: body }
      res.writeHead(200, { "Content-Type": "application/json" })
      res.end(JSON.stringify({ ok: true, seen: last }))
    })
  })
  await new Promise(function (resolve) { upstream.listen(0, "127.0.0.1", resolve) })
  const upstreamPort = upstream.address().port
  const state = { port: upstreamPort, ready: false, error: "Wiki 服务正在启动" }
  const app = createApp({ routes: [], studyDbPath: ":memory:", wikiState: state })
  await app.listen(0)
  try {
    let r = await request(app.server, "GET", "/wiki/api/health")
    assert.equal(r.status, 503)
    assert.equal(JSON.parse(r.body).error, "Wiki 服务正在启动")

    state.ready = true
    r = await request(app.server, "POST", "/wiki/api/ask", JSON.stringify({ q: "缓冲池" }))
    assert.equal(r.status, 200)
    assert.equal(last.url, "/api/ask")
    assert.equal(last.method, "POST")
    assert.deepEqual(JSON.parse(last.body), { q: "缓冲池" })
  } finally {
    await app.close()
    await new Promise(function (resolve) { upstream.close(resolve) })
  }
})

test("上游在响应已发出后断开：代理 destroy 而不是写头崩溃", async function () {
  const upstream = http.createServer(function (req, res) {
    res.writeHead(200, { "Content-Type": "application/json" })
    res.write('{"partial":')
    // 不写结尾，直接销毁 socket，模拟中断
    setTimeout(function () { res.socket.destroy() }, 20)
  })
  await new Promise(function (resolve) { upstream.listen(0, "127.0.0.1", resolve) })
  const proxy = createWikiProxy(() => ({ port: upstream.address().port, ready: true, error: null }))
  const server = http.createServer(function (req, res) { proxy(req, req.url, res) })
  await new Promise(function (resolve) { server.listen(0, "127.0.0.1", resolve) })
  try {
    // 关键：请求本身不应让进程抛 ERR_HTTP_HEADERS_SENT 而崩溃；响应可能不完整。
    await request(server, "GET", "/wiki/api/health")
  } finally {
    server.close()
    upstream.close()
  }
})
