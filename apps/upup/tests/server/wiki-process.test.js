"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const { startWikiProcess } = require("../../server/wiki-process.js")

function fakeChild() {
  const handlers = {}
  const child = {
    stdout: { on: (e, cb) => { handlers["out:" + e] = cb } },
    stderr: { on: (e, cb) => { handlers["err:" + e] = cb } },
    once: () => {},
    kill: () => {}
  }
  return { child: child, handlers: handlers }
}

test("spawn 失败时返回 error 且不抛异常", async () => {
  const result = await startWikiProcess({
    port: 18999, waitMs: 0,
    spawnFn: () => { throw new Error("spawn ENOENT") }
  })
  assert.match(result.error, /ENOENT/)
  assert.equal(result.ready, undefined)
})

test("spawn 成功但服务不就绪时 15 秒轮询后返回中文错误", async () => {
  function fakeChild() {
    return {
      stdout: { on: () => {} },
      stderr: { on: () => {} },
      once: () => {},
      kill: () => {}
    }
  }
  const result = await startWikiProcess({ port: 18998, waitMs: 0, spawnFn: () => fakeChild() })
  assert.match(result.error, /Wiki 服务未在 15 秒内就绪/)
  assert.ok(result.child)
})
