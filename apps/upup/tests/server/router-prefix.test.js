"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const http = require("node:http")

function request(server, path) {
  return new Promise((resolve, reject) => {
    const addr = server.address()
    const req = http.request({ host: "127.0.0.1", port: addr.port, path, method: "GET" }, res => {
      let body = ""
      res.on("data", c => { body += c })
      res.on("end", () => resolve({ status: res.statusCode, body }))
    })
    req.on("error", reject)
    req.end()
  })
}

test("/study/ 返回 study 首页且资源路径带前缀", async () => {
  const { createApp } = require("../../server/app.js")
  const app = createApp()
  await app.listen(0)
  try {
    const r = await request(app.server, "/study/")
    assert.equal(r.status, 200)
    assert.ok(r.body.indexOf('src="/study/app.js"') >= 0)
  } finally { await app.close() }
})

test("/study/api/health 命中 study 路由（200 且含 study 字段）", async () => {
  const { createApp } = require("../../server/app.js")
  const app = createApp()
  await app.listen(0)
  try {
    const r = await request(app.server, "/study/api/health")
    assert.equal(r.status, 200)
    const body = JSON.parse(r.body)
    assert.equal(body.ok, true)
    assert.ok(body.bank, "响应应含 study 的 bank 统计字段")
    assert.ok(body.learning, "响应应含 study 的 learning 字段")
  } finally { await app.close() }
})
