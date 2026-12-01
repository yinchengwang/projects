"use strict"
/**
 * login-ui.test.js —— 登录页与前端会话接线
 *
 * 这里测的是「接线是否真的接上了」：页面壳有没有引 session.js、
 * 登录成功后有没有把远端存储挂到 window、登出有没有摘掉。
 * 真正的 Cookie 行为在 tests/server/login.test.js。
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")

const WEB = path.resolve(__dirname, "..", "..", "client")

function read (rel) {
  return fs.readFileSync(path.join(WEB, rel), "utf8")
}

test("首页导航有登录入口", function () {
  const html = read("index.html")
  assert.ok(html.indexOf('href="/login.html"') >= 0, "首页应有登录入口")
})

test("登录页有邮箱、密码、提交按钮与错误区", function () {
  const html = read("login.html")
  assert.ok(html.indexOf('id="email"') >= 0, "缺邮箱输入框")
  assert.ok(html.indexOf('id="password"') >= 0, "缺密码输入框")
  assert.ok(html.indexOf('type="submit"') >= 0, "缺提交按钮")
  assert.ok(html.indexOf('id="err"') >= 0, "缺错误区")
  assert.ok(html.indexOf('autocomplete="current-password"') >= 0, "密码框应支持密码管理器")
  assert.ok(html.indexOf("/login.css") >= 0, "登录页应引样式")
  assert.ok(html.indexOf("/cjs-loader.js") >= 0, "登录页需要 cjs-loader 才能取远端存储模块")
})

test("登录脚本：POST /api/login，成功后启用远端存储再跳首页", function () {
  const js = read("login.js")
  assert.ok(js.indexOf('"/api/login"') >= 0, "应调用 /api/login")
  assert.ok(js.indexOf("createRemoteStorage") >= 0 || js.indexOf("enableRemoteStorage") >= 0,
    "登录成功后应启用远端存储")
  assert.ok(js.indexOf("UPUP_REMOTE_STORAGE") >= 0, "应挂 window.UPUP_REMOTE_STORAGE")
  assert.ok(js.indexOf("hydrate") >= 0, "启用远端存储前应先 hydrate")
  assert.ok(/location\.href = "\/"/.test(js), "成功后应回首页")
  assert.ok(js.indexOf("/api/logout") >= 0, "应支持登出")
})

test("登出会销毁远端实例并摘掉全局引用，回到 localStorage 模式", function () {
  const js = read("login.js")
  assert.ok(js.indexOf("disableRemoteStorage()") >= 0, "登出应调 disableRemoteStorage")
  const session = read("session.js")
  const idx = session.indexOf("function disableRemoteStorage")
  assert.ok(idx > 0)
  const body = session.slice(idx, idx + 400)
  assert.ok(body.indexOf("dispose(true)") >= 0, "disableRemoteStorage 应先 dispose 并清镜像")
  assert.ok(body.indexOf("UPUP_REMOTE_STORAGE = undefined") >= 0,
    "登出后应清空 window.UPUP_REMOTE_STORAGE")
})

test("五个模块壳都引了 session.js，且 boot 前等会话就绪", function () {
  const shells = ["workbench", "knowledge", "aitimer", "trip", "games"]
  shells.forEach(function (name) {
    const html = read(path.join(name, "shell.html"))
    assert.ok(html.indexOf("/session.js") >= 0, name + " 的壳应引 session.js")
    assert.ok(html.indexOf("/cjs-loader.js") >= 0, name + " 的壳应引 cjs-loader.js")
    const js = read(path.join(name, "browser.js"))
    assert.ok(js.indexOf("UPUP_SESSION") >= 0, name + " 应在 boot 前等会话就绪")
  })
})

test("session.js：未登录返回 false 且不挂远端存储", function () {
  // 用假的 window/CJS/fetch 跑一遍 bootstrap，确认未登录时不切换模式。
  const source = fs.readFileSync(path.join(WEB, "session.js"), "utf8")
  const sandbox = {
    console: console,
    fetch: function () { return Promise.resolve({ ok: false, status: 401, json: () => Promise.resolve({}) }) },
    CJS: { load: function () { throw new Error("未登录不应加载远端存储模块") } },
    addEventListener: function () {},
    dispatchEvent: function () {},
    Event: function () {}
  }
  sandbox.window = sandbox
  const run = new Function("window", "console", "fetch", "CJS", "globalThis", source)
  run(sandbox, console, sandbox.fetch, sandbox.CJS, sandbox)
  return sandbox.UPUP_SESSION.ready.then(function (loggedIn) {
    assert.equal(loggedIn, false)
    assert.equal(sandbox.UPUP_REMOTE_STORAGE, undefined, "未登录不应启用远端存储")
  })
})

test("session.js：已登录时挂上远端存储并完成 hydrate", function () {
  const source = fs.readFileSync(path.join(WEB, "session.js"), "utf8")
  let hydrated = false
  let patchedBody = null
  const remoteStub = {
    hydrate: function () {
      hydrated = true
      return Promise.resolve()
    },
    set: function (k, v) { patchedBody = { k: k, v: v } }
  }
  const sandbox = {
    console: console,
    fetch: function () { return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ data: {}, version: 0 }) }) },
    CJS: {
      load: function (p) {
        assert.equal(p, "/shared/core/remote-storage.js")
        return Promise.resolve({ createRemoteStorage: function (fn, bucket, opts) {
          assert.equal(bucket, "db")
          assert.ok(opts && opts.userId !== undefined, "创建远端存储必须传 userId（镜像按用户隔离）")
          return remoteStub
        } })
      }
    },
    addEventListener: function () {},
    dispatchEvent: function () {},
    Event: function () {}
  }
  sandbox.window = sandbox
  const run = new Function("window", "console", "fetch", "CJS", "globalThis", source)
  run(sandbox, console, sandbox.fetch, sandbox.CJS, sandbox)
  return sandbox.UPUP_SESSION.ready.then(function (loggedIn) {
    assert.equal(loggedIn, true)
    assert.equal(hydrated, true, "启用远端存储前必须 hydrate")
    assert.equal(sandbox.UPUP_REMOTE_STORAGE, remoteStub, "应挂到 window.UPUP_REMOTE_STORAGE")
    assert.equal(patchedBody, null)
  })
})
