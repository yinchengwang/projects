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
  const api = require("../../shared/games/api.js")
  await api.getScores("tetris", 10)
  assert.strictEqual(calls[0].url, "/api/games/scores?game=tetris&limit=10")
})

test("getScores 拆出 scores 数组", async function () {
  fakeFetch({ ok: true, scores: [{ id: 1, score: 100 }] })
  const api = require("../../shared/games/api.js")
  const list = await api.getScores("tetris")
  assert.strictEqual(list.length, 1)
  assert.strictEqual(list[0].score, 100)
})

test("saveScore 发 POST 且带 JSON 体", async function () {
  const calls = fakeFetch({ ok: true, id: 7, rank: 1, isBest: true, score: 300 })
  const api = require("../../shared/games/api.js")
  const r = await api.saveScore({ game: "tetris", score: 300, durationMs: 1000 })
  assert.strictEqual(calls[0].opts.method, "POST")
  assert.strictEqual(calls[0].opts.headers["Content-Type"], "application/json")
  assert.deepStrictEqual(JSON.parse(calls[0].opts.body), {
    game: "tetris", score: 300, durationMs: 1000
  })
  assert.strictEqual(r.isBest, true)
  assert.strictEqual(r.rank, 1)
})

test("saveScore 拆出 deduped 标记（服务端去重时为 true）", async function () {
  fakeFetch({ ok: true, id: 7, rank: 1, isBest: true, score: 300, deduped: true })
  const api = require("../../shared/games/api.js")
  const r = await api.saveScore({ game: "tetris", score: 300, durationMs: 1000 })
  assert.strictEqual(r.deduped, true, "deduped 要能被客户端看到")
})

test("saveScore 没带 deduped 字段时返回 false（不能是 undefined）", async function () {
  fakeFetch({ ok: true, id: 7, rank: 1, isBest: true, score: 300 })
  const api = require("../../shared/games/api.js")
  const r = await api.saveScore({ game: "tetris", score: 300, durationMs: 1000 })
  assert.strictEqual(r.deduped, false)
})

test("saveScore 原样带上 detail 里的条目标识", async function () {
  const calls = fakeFetch({ ok: true, id: 7, rank: 1, isBest: true, score: 300 })
  const api = require("../../shared/games/api.js")
  await api.saveScore({
    game: "snake",
    score: 320,
    durationMs: 0,
    detail: { migrated: true, from: "localStorage", itemKey: "score:snake" }
  })
  const body = JSON.parse(calls[0].opts.body)
  assert.strictEqual(body.detail.itemKey, "score:snake", "条目标识要原样传给服务端")
  assert.strictEqual(body.detail.migrated, true)
})

test("getOverview 拆出 overview", async function () {
  fakeFetch({ ok: true, overview: { snake: { best: 10 } } })
  const api = require("../../shared/games/api.js")
  const o = await api.getOverview()
  assert.strictEqual(o.snake.best, 10)
})

test("saveProgress 用 POST", async function () {
  const calls = fakeFetch({ ok: true })
  const api = require("../../shared/games/api.js")
  await api.saveProgress("sudoku", "chapter:1", { stars: 3 })
  assert.strictEqual(calls[0].opts.method, "POST")
  assert.strictEqual(calls[0].url, "/api/games/progress")
})

test("getMeta 拼对 URL 并拆出 value", async function () {
  const calls = fakeFetch({ ok: true, value: "v1" })
  const api = require("../../shared/games/api.js")
  const v = await api.getMeta("migrated_from_localstorage")
  assert.strictEqual(calls[0].url, "/api/games/meta?key=migrated_from_localstorage")
  assert.strictEqual(calls[0].opts.method, undefined)
  assert.strictEqual(v, "v1")
})

test("getMeta 没有值时返回 null", async function () {
  fakeFetch({ ok: true, value: null })
  const api = require("../../shared/games/api.js")
  const v = await api.getMeta("migrated_from_localstorage")
  assert.strictEqual(v, null)
})

test("getMeta 响应体没有 value 字段时也返回 null", async function () {
  fakeFetch({ ok: true })
  const api = require("../../shared/games/api.js")
  const v = await api.getMeta("migrated_from_localstorage")
  assert.strictEqual(v, null, "响应体缺 value 字段时不能返回 undefined")
})

test("getMeta 把返回值统一成字符串", async function () {
  fakeFetch({ ok: true, value: 1 })
  const api = require("../../shared/games/api.js")
  const v = await api.getMeta("migrated_from_localstorage")
  assert.strictEqual(v, "1", "meta 的值应当统一成字符串")
})

test("getMeta 的 key 会被 URL 编码", async function () {
  const calls = fakeFetch({ ok: true, value: null })
  const api = require("../../shared/games/api.js")
  await api.getMeta("a b&c")
  assert.strictEqual(calls[0].url, "/api/games/meta?key=a%20b%26c")
})

test("setMeta 用 POST 且带 JSON 体", async function () {
  const calls = fakeFetch({ ok: true })
  const api = require("../../shared/games/api.js")
  const r = await api.setMeta("migrated_from_localstorage", "v1")
  assert.strictEqual(calls[0].opts.method, "POST")
  assert.strictEqual(calls[0].url, "/api/games/meta")
  assert.strictEqual(calls[0].opts.headers["Content-Type"], "application/json")
  assert.deepStrictEqual(JSON.parse(calls[0].opts.body), {
    key: "migrated_from_localstorage", value: "v1"
  })
  assert.strictEqual(r, true)
})

test("共享常量模块是浏览器安全的纯 JS（不含 node: 内置模块）", function () {
  const src = require("node:fs").readFileSync(
    require.resolve("../../shared/games/constants.js"), "utf8"
  )
  // 只看代码行（去掉注释）—— 注释里提到 node:sqlite 不算依赖
  const code = src.split("\n").filter(function (line) {
    const t = line.trim()
    return t.indexOf("//") !== 0 && t.indexOf("*") !== 0
  }).join("\n")
  assert.ok(code.indexOf("node:") === -1, "constants.js 的代码里不能出现 node: 内置模块")
  assert.ok(code.indexOf("require(") === -1, "constants.js 不该有依赖")
})

test("meta 键名白名单：只放行迁移标记本身和 .done: 前缀", function () {
  const c = require("../../shared/games/constants.js")
  assert.strictEqual(c.isAllowedMetaKey(c.MIGRATION_FLAG), true)
  assert.strictEqual(c.isAllowedMetaKey(c.MIGRATION_FLAG + ".done:score:sudoku"), true)
  assert.strictEqual(c.isAllowedMetaKey(c.MIGRATION_FLAG + ".done:"), false, "光前缀不行")
  assert.strictEqual(c.isAllowedMetaKey("some_other_key"), false)
  assert.strictEqual(c.isAllowedMetaKey(""), false)
})

test("已迁条目前缀由 MIGRATION_FLAG 派生，不是手工另写一份", function () {
  const c = require("../../shared/games/constants.js")
  assert.strictEqual(c.MIGRATION_DONE_PREFIX, c.MIGRATION_FLAG + ".done:")
})

test("接口报错时 Promise reject", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 200,
      ok: true,
      json: function () { return Promise.resolve({ ok: false, error: "缺少 game 参数" }) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getScores("") })
})

test("网络异常时 Promise reject", async function () {
  global.fetch = function () { return Promise.reject(new Error("网络断了")) }
  const api = require("../../shared/games/api.js")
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
  const api = require("../../shared/games/api.js")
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
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /服务端出错/)
})

test("HTTP 500 即使返回体带 ok:true 也判为失败", async function () {
  fakeFetch({ ok: true, overview: { snake: { best: 10 } } }, 500)
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() })
})

test("HTTP 500 的错误信息带上状态码", async function () {
  fakeFetch({ ok: true }, 500)
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /500/)
})

test("HTTP 500 且返回体带 error 时优先用 error 原文", async function () {
  fakeFetch({ ok: false, error: "服务端出错" }, 500)
  const api = require("../../shared/games/api.js")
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
  const api = require("../../shared/games/api.js")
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
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /502/)
})

test("状态码为 0 时判为失败（0 不是合法 HTTP 状态码）", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 0,
      ok: true,
      json: function () { return Promise.resolve({ ok: true, overview: { snake: { best: 10 } } }) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() })
})

test("状态码为 0 时错误信息带上 0", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 0,
      ok: true,
      json: function () { return Promise.resolve({ ok: true, overview: {} }) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() }, /0/)
})

test("状态码为 NaN 时判为失败（NaN 不是合法 HTTP 状态码）", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: NaN,
      ok: true,
      json: function () { return Promise.resolve({ ok: true, overview: { snake: { best: 10 } } }) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() })
})

test("未提供状态码时跳过状态码闸门，落到 ok 判断", async function () {
  global.fetch = function () {
    return Promise.resolve({
      ok: true,
      json: function () { return Promise.resolve({ ok: true, overview: { snake: { best: 10 } } }) }
    })
  }
  const api = require("../../shared/games/api.js")
  const o = await api.getOverview()
  assert.strictEqual(o.snake.best, 10)
})

test("未提供状态码且返回体无 ok 时判为失败", async function () {
  global.fetch = function () {
    return Promise.resolve({
      ok: true,
      json: function () { return Promise.resolve({ error: "缺少 game 参数" }) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.getScores("") }, /缺少 game 参数/)
})

test("解析失败原因是 AbortError 时保留原始错误，不说非 JSON", async function () {
  const aborted = new Error("The user aborted a request.")
  aborted.name = "AbortError"
  global.fetch = function () {
    return Promise.resolve({
      status: 200,
      ok: true,
      json: function () { return Promise.reject(aborted) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(
    function () { return api.getOverview() },
    function (err) {
      assert.strictEqual(err.name, "AbortError", "应原样抛出 AbortError")
      assert.ok(err.message.indexOf("非 JSON") === -1, "不应把 AbortError 误报为非 JSON")
      assert.ok(err.message.indexOf("aborted") !== -1, "应保留 AbortError 的原始信息")
      return true
    }
  )
})

test("解析失败原因无 status 时错误信息不出现 undefined", async function () {
  const aborted = new Error("请求超时")
  aborted.name = "AbortError"
  global.fetch = function () {
    return Promise.resolve({
      json: function () { return Promise.reject(aborted) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(
    function () { return api.getOverview() },
    function (err) {
      assert.ok(err.message.indexOf("undefined") === -1, "错误信息不应出现 undefined")
      return true
    }
  )
})

// ==================== 清空接口 ====================

test("clearAll 发 DELETE 且不带 game 参数时清全部", async function () {
  const calls = fakeFetch({ ok: true, scores: 3, progress: 2, achievements: 1 })
  const api = require("../../shared/games/api.js")
  const r = await api.clearAll()
  assert.strictEqual(calls[0].url, "/api/games/scores")
  assert.strictEqual(calls[0].opts.method, "DELETE")
  assert.strictEqual(r.scores, 3)
  assert.strictEqual(r.progress, 2)
  assert.strictEqual(r.achievements, 1)
})

test("clearAll 带 game 参数时拼上查询串", async function () {
  const calls = fakeFetch({ ok: true, scores: 1, progress: 0, achievements: 0 })
  const api = require("../../shared/games/api.js")
  await api.clearAll("snake")
  assert.strictEqual(calls[0].url, "/api/games/scores?game=snake")
  assert.strictEqual(calls[0].opts.method, "DELETE")
})

test("clearAll 缺字段时归零（不能是 undefined）", async function () {
  fakeFetch({ ok: true })
  const api = require("../../shared/games/api.js")
  const r = await api.clearAll()
  assert.strictEqual(r.scores, 0)
  assert.strictEqual(r.progress, 0)
  assert.strictEqual(r.achievements, 0)
})

test("clearAll 接口报错时 Promise reject", async function () {
  global.fetch = function () {
    return Promise.resolve({
      status: 500,
      ok: false,
      json: function () { return Promise.resolve({ ok: false, error: "清空成绩失败" }) }
    })
  }
  const api = require("../../shared/games/api.js")
  await assert.rejects(function () { return api.clearAll() }, /清空成绩失败/)
})
