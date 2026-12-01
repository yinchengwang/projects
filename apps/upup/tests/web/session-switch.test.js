"use strict"
/**
 * session-switch.test.js —— 切换账号时序与失败保镜像
 *
 * (a) retireRemoteStorage：flush({keepalive:true}) 成功 → dispose(true)，失败 → dispose(false)；
 * (b) login.js：retire 必须在 POST /api/login 之前，enable 在登录成功之后。
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")

const WEB = path.join(__dirname, "..", "..", "client")
const sessionSource = fs.readFileSync(path.join(WEB, "session.js"), "utf8")
const loginSource = fs.readFileSync(path.join(WEB, "login.js"), "utf8")

function makeSessionSandbox (flushResult) {
  const events = []
  const old = {
    userId: "old",
    flush: function (opts) {
      events.push("flush:" + JSON.stringify(opts))
      return flushResult
    },
    dispose: function (clear) { events.push("dispose:" + !!clear) }
  }
  const sandbox = {
    console: console,
    fetch: function () { return Promise.resolve({ ok: false, status: 401 }) }, // bootstrap 未登录
    CJS: { load: function () { return Promise.resolve({ createRemoteStorage: function () { return {} } }) } },
    addEventListener: function () {},
    dispatchEvent: function () {},
    Event: function () {},
    UPUP_REMOTE_STORAGE: old
  }
  sandbox.window = sandbox
  const run = new Function("window", "console", "fetch", "CJS", "globalThis", sessionSource)
  run(sandbox, console, sandbox.fetch, sandbox.CJS, sandbox)
  return { sandbox: sandbox, events: events, old: old }
}

test("retireRemoteStorage：flush 成功 → dispose(true)，清空全局引用", async function () {
  const ctx = makeSessionSandbox(Promise.resolve(true))
  await ctx.sandbox.UPUP_SESSION.ready
  ctx.events.length = 0
  await ctx.sandbox.UPUP_SESSION.retireRemoteStorage()
  assert.deepEqual(ctx.events, ['flush:{"keepalive":true}', "dispose:true"])
  assert.equal(ctx.sandbox.UPUP_REMOTE_STORAGE, undefined)
})

test("retireRemoteStorage：flush 返回 false → dispose(false)，保留镜像", async function () {
  const ctx = makeSessionSandbox(Promise.resolve(false))
  await ctx.sandbox.UPUP_SESSION.ready
  ctx.events.length = 0
  await ctx.sandbox.UPUP_SESSION.retireRemoteStorage()
  assert.deepEqual(ctx.events, ['flush:{"keepalive":true}', "dispose:false"],
    "flush 失败时不能清镜像，否则 A 的脏数据既没上传也没镜像")
})

test("retireRemoteStorage：flush 抛异常也 dispose(false)", async function () {
  const ctx = makeSessionSandbox(Promise.reject(new Error("离线")))
  await ctx.sandbox.UPUP_SESSION.ready
  ctx.events.length = 0
  await ctx.sandbox.UPUP_SESSION.retireRemoteStorage()
  assert.deepEqual(ctx.events, ['flush:{"keepalive":true}', "dispose:false"])
})

test("login.js：retire 在 /api/login 之前，enable 在登录成功之后", async function () {
  const events = []
  let submitHandler = null
  const el = function (extra) {
    return Object.assign({ textContent: "", value: "", disabled: false, appendChild: function () {} }, extra || {})
  }
  const form = el({ addEventListener: function (name, fn) { if (name === "submit") submitHandler = fn } })
  const doc = {
    querySelector: function (sel) {
      return {
        "#login-form": form, "#err": el(), "#hint": el(), "#submit": el(),
        "#email": el({ value: "a@e.com" }), "#password": el({ value: "p" })
      }[sel] || null
    },
    body: { classList: { add: function () {} } },
    createElement: function () { return el() }
  }
  const sandbox = {
    console: console,
    document: doc,
    sessionStorage: { getItem: function () { return null }, setItem: function () {}, removeItem: function () {} },
    location: { href: "" },
    UPUP_SESSION: {
      ready: Promise.resolve(false),
      retireRemoteStorage: function () { events.push("retire"); return Promise.resolve() },
      enableRemoteStorage: function () { events.push("enable"); return Promise.resolve({}) },
      disableRemoteStorage: function () {}
    },
    fetch: function (url) {
      events.push("fetch:" + url)
      if (url === "/api/login") return Promise.resolve({ ok: true, json: function () { return Promise.resolve({ ok: true }) } })
      return Promise.resolve({ ok: true, json: function () { return Promise.resolve({}) } })
    }
  }
  sandbox.window = sandbox
  const run = new Function("console", "document", "fetch", "sessionStorage", "location", "window", "globalThis", loginSource)
  run(console, doc, sandbox.fetch, sandbox.sessionStorage, sandbox.location, sandbox, sandbox)
  assert.ok(submitHandler, "应注册 submit 处理器")
  submitHandler({ preventDefault: function () {} })
  // 等微任务链走完
  for (let i = 0; i < 10; i += 1) await Promise.resolve()
  assert.deepEqual(events, ["retire", "fetch:/api/login", "enable"],
    "必须先在旧 cookie 下冲刷旧实例，再登录，最后 hydrate 新实例")
})
