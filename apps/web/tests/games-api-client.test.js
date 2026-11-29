"use strict"
/**
 * games-api-client.test.js —— 浏览器侧 API 封装
 *
 * 用一个假 fetch 验证：URL 拼法、参数传递、返回值拆包。
 */

const test = require("node:test")
const assert = require("node:assert")

/** 记录调用并返回预设结果。status 默认 200，ok 由 status 推导 */
function fakeFetch (payload, status) {
  const calls = []
  const code = status === undefined ? 200 : status
  global.fetch = function (url, opts) {
    calls.push({ url: url, opts: opts })
    return Promise.resolve({
      status: code,
      ok: code >= 200 && code < 300,
      json: function () { return Promise.resolve(payload) }
    })
  }
  return calls
}

test("getScores 拼对 URL", async function () {
  const calls = fakeFetch({ ok: true, scores: [] })
  const api = require("../shared/games/api.js")
  await api.getScores("tetris", 10)
  assert.strictEqual(calls[0].url, "/api/games/scores?game=tetris&limit=10")
})

test("getScores 拆出 scores 数组", async function () {
  fakeFetch({ ok: true, scores: [{ id: 1, score: 100 }] })
  const api = require("../shared/games/api.js")
  const list = await api.getScores("tetris")
  assert.strictEqual(list.length, 1)
  assert.strictEqual(list[0].score, 100)
})

test("saveScore 发 POST 且带 JSON 体", async function () {
  const calls = fakeFetch({ ok: true, id: 7, rank: 1, isBest: true, score: 300 })
  const api = require("../shared/games/api.js")
  const r = await api.saveScore({ game: "tetris", score: 300, durationMs: 1000 })
  assert.strictEqual(calls[0].opts.method, "POST")
  assert.strictEqual(calls[0].opts.headers["Content-Type"], "application/json")
  assert.deepStrictEqual(JSON.parse(calls[0].opts.body), {
    game: "tetris", score: 300, durationMs: 1000
  })
  assert.strictEqual(r.isBest, true)
  assert.strictEqual(r.rank, 1)
})

test("getOverview 拆出 overview", async function () {
  fakeFetch({ ok: true, overview: { snake: { best: 10 } } })
  const api = require("../shared/games/api.js")
  const o = await api.getOverview()
  assert.strictEqual(o.snake.best, 10)
})

test("saveProgress 用 POST", async function () {
  const calls = fakeFetch({ ok: true })
  const api = require("../shared/games/api.js")
  await api.saveProgress("sudoku", "chapter:1", { stars: 3 })
  assert.strictEqual(calls[0].opts.method, "POST")
  assert.strictEqual(calls[0].url, "/api/games/progress")
})

test("接口报错时 Promise reject", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 200,
      ok: true,
      json: function () { return Promise.resolve({ ok: false, error: "缺少 game 参数" }) }
    })
  }
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getScores("") })
})

test("网络异常时 Promise reject", async function () {
  global.fetch = function () { return Promise.reject(new Error("网络断了")) }
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() })
})

test("响应体缺 ok 字段时也判定为失败（GET 类 500 的返回形态）", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 500,
      ok: false,
      json: function () { return Promise.resolve({ error: "服务端出错" }) }
    })
  }
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getScores("tetris") })
})

test("响应体缺 ok 字段时错误信息取自 error", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 500,
      ok: false,
      json: function () { return Promise.resolve({ error: "服务端出错" }) }
    })
  }
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /服务端出错/)
})

test("HTTP 500 即使返回体带 ok:true 也判为失败", async function () {
  fakeFetch({ ok: true, overview: { snake: { best: 10 } } }, 500)
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() })
})

test("HTTP 500 的错误信息带上状态码", async function () {
  fakeFetch({ ok: true }, 500)
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /500/)
})

test("HTTP 500 且返回体带 error 时优先用 error 原文", async function () {
  fakeFetch({ ok: false, error: "服务端出错" }, 500)
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /服务端出错/)
})

test("HTTP 200 但返回体非 JSON 时错误信息可读", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 200,
      ok: true,
      json: function () { return Promise.reject(new SyntaxError("Unexpected token < in JSON at position 0")) }
    })
  }
  const api = require("../shared/games/api.js")
  await assert.rejects(
    function () { return api.getOverview() },
    function (err) {
      assert.ok(err.message.indexOf("Unexpected token") === -1, "不应把 SyntaxError 原文抛给用户")
      assert.ok(err.message.indexOf("非 JSON") !== -1, "错误信息应说明返回非 JSON")
      assert.ok(err.message.indexOf("200") !== -1, "错误信息应带上 HTTP 状态码")
      return true
    }
  )
})

test("HTTP 502 返回 HTML 错误页时报出 502", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 502,
      ok: false,
      json: function () { return Promise.reject(new SyntaxError("Unexpected token < in JSON at position 0")) }
    })
  }
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /502/)
})
