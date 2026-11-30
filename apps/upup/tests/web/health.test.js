"use strict"
/**
 * health.test.js —— 组合健康检查（study 同进程 / wiki 内部子进程）
 */

const test = require("node:test")
const assert = require("node:assert")
const { checkBackends } = require("../../server/health.js")

test("checkBackends：study 恒在线，wiki 状态来自传入的 wikiState", async function () {
  const r = await checkBackends({ ready: true, error: null })
  assert.strictEqual(r.study.ok, true)
  assert.strictEqual(r.study.url, "/study/")
  assert.strictEqual(r.wiki.ok, true)
  assert.strictEqual(r.wiki.url, "/wiki/")
})

test("checkBackends：wiki 未就绪时透传错误文案", async function () {
  const r = await checkBackends({ ready: false, error: "Wiki 服务未在 15 秒内就绪" })
  assert.strictEqual(r.wiki.ok, false)
  assert.strictEqual(r.wiki.error, "Wiki 服务未在 15 秒内就绪")
})

test("checkBackends：未传 wikiState 时给出默认未启动状态", async function () {
  const r = await checkBackends()
  assert.strictEqual(r.wiki.ok, false)
  assert.strictEqual(r.wiki.error, "未启动")
})
