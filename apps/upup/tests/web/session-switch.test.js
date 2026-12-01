"use strict"
/**
 * session-switch.test.js —— 切换账号时 enableRemoteStorage 必须销毁旧实例
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")

const WEB = path.join(__dirname, "..", "..", "client")
const source = fs.readFileSync(path.join(WEB, "session.js"), "utf8")

test("连续两次 enableRemoteStorage：旧实例先 flush 再 dispose", async function () {
  const events = []
  const old = {
    userId: "old",
    flush: function () { events.push("old.flush"); return Promise.resolve(true) },
    dispose: function (clear) { events.push("old.dispose:" + !!clear) }
  }
  let createCount = 0
  const sandbox = {
    console: console,
    // bootstrap 阶段返回未登录，避免它提前 dispose 掉我们准备的 old 实例
    fetch: function () {
      if (!sandbox.bootstrapDone) return Promise.resolve({ ok: false, status: 401 })
      return Promise.resolve({
        ok: true, status: 200,
        json: function () { return Promise.resolve({ userId: 2 }) }
      })
    },
    CJS: {
      load: function () {
        return Promise.resolve({ createRemoteStorage: function () {
          createCount += 1
          return {
            userId: "new" + createCount,
            hydrate: function () { events.push("new" + createCount + ".hydrate"); return Promise.resolve() },
            flush: function () { return Promise.resolve(true) },
            dispose: function () {}
          }
        } })
      }
    },
    addEventListener: function () {},
    dispatchEvent: function () {},
    Event: function () {},
    UPUP_REMOTE_STORAGE: old
  }
  sandbox.window = sandbox
  const run = new Function("window", "console", "fetch", "CJS", "globalThis", source)
  // bootstrap 也会跑一次，先等它结束
  run(sandbox, console, sandbox.fetch, sandbox.CJS, sandbox)
  await sandbox.UPUP_SESSION.ready
  events.length = 0
  sandbox.bootstrapDone = true

  await sandbox.UPUP_SESSION.enableRemoteStorage()
  assert.deepEqual(events, ["old.flush", "old.dispose:true", "new1.hydrate"],
    "必须先冲刷旧实例再销毁，最后才 hydrate 新实例")
  assert.notEqual(sandbox.UPUP_REMOTE_STORAGE, old)
})
