"use strict"
/**
 * platform-browser.test.js —— 导航三件套的「浏览器同构」回归
 *
 * 缺陷：三处导航原本写成 `global.history.xxx`。浏览器里**没有** `global` 这个
 * 标识符（`global` 只是 Node 的别名），所以 navigateTo / navigateBack / switchTab
 * 在真实浏览器里必抛 `ReferenceError: global is not defined` —— 全站 27 处调用点
 * （workbench / knowledge / trip 的返回、快捷入口等）全部失效。
 *
 * 为什么 platform.test.js 抓不到：它在 Node 里手动装了 `global.history` 桩，
 * Node 恰好有 `global`，于是缺陷被环境差异掩盖。
 *
 * 本套件的做法：用 vm 造一个**只有 window / document / history、没有 global** 的
 * 沙箱（浏览器同构），把同一份 shared/platform.js 载进去跑，再断言三个导航函数
 * 真的调到了 history 的对应方法。把源码改回 `global.history` 时本套件必红。
 */

const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")

const ROOT = path.resolve(__dirname, "..", "..")
const SRC = path.join(ROOT, "shared", "platform.js")

/**
 * 造一个浏览器同构沙箱：有 window / document / history，没有 global。
 * @returns {{sandbox: object, calls: Array, platform: object}}
 */
function makeBrowserSandbox () {
  /** 记录 history 上被调用的方法及参数 */
  const calls = []

  const historyStub = {
    pushState: function (state, title, url) { calls.push(["pushState", state, title, url]) },
    replaceState: function (state, title, url) { calls.push(["replaceState", state, title, url]) },
    back: function () { calls.push(["back"]) },
    length: 1
  }

  /** 极简 DOM 桩：只够 platform.js 的 isBrowser 判定与浮层懒建 */
  function makeNode (tag) {
    return {
      tagName: String(tag).toUpperCase(),
      style: {},
      value: "",
      className: "",
      textContent: "",
      children: [],
      appendChild: function () {},
      removeChild: function () {},
      setAttribute: function () {},
      addEventListener: function () {},
      classList: { add: function () {}, remove: function () {} },
      querySelector: function () { return null }
    }
  }

  const documentStub = {
    createElement: makeNode,
    createTextNode: function (text) { return { textContent: String(text) } },
    body: makeNode("body"),
    getElementById: function () { return null },
    querySelector: function () { return null },
    addEventListener: function () {}
  }

  const windowStub = {
    history: historyStub,
    location: { href: "/", pathname: "/" },
    document: documentStub
  }

  const sandbox = {
    window: windowStub,
    document: documentStub,
    // 真实浏览器里 history / location 也是全局标识符，一并给出
    history: historyStub,
    location: windowStub.location,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    console: console,
    navigator: {},
    Date: Date,
    JSON: JSON,
    Math: Math,
    Object: Object,
    Array: Array,
    String: String,
    Number: Number,
    Boolean: Boolean,
    RegExp: RegExp,
    Error: Error,
    Promise: Promise
    // 关键：**不提供 global** —— 浏览器里就没有这个标识符
  }

  vm.createContext(sandbox)
  // UMD 走 else 分支（沙箱里没有 module），把工厂结果挂到 root.AlgoPlanPlatform
  vm.runInContext(fs.readFileSync(SRC, "utf8"), sandbox, { filename: SRC })

  return { sandbox: sandbox, calls: calls, platform: sandbox.AlgoPlanPlatform }
}

test("沙箱是浏览器同构的：有 window/document，没有 global", function () {
  const env = makeBrowserSandbox()
  assert.equal(typeof env.sandbox.window, "object", "沙箱要有 window")
  assert.equal(typeof env.sandbox.document, "object", "沙箱要有 document")
  assert.equal(typeof env.sandbox.global, "undefined", "沙箱里不能有 global（浏览器就没有）")
  // UMD 必须挂到全局，说明走的是浏览器分支
  assert.ok(env.platform, "platform.js 要挂到 window.AlgoPlanPlatform（实为 globalThis）")
})

test("navigateTo：浏览器里调到 window.history.pushState 且不抛错", function () {
  const env = makeBrowserSandbox()
  assert.doesNotThrow(function () { env.platform.navigateTo("/x") })
  assert.equal(env.calls.length, 1, "只调一次 history 方法")
  assert.equal(env.calls[0][0], "pushState")
  assert.equal(env.calls[0][1].url, "/x", "state 要带 url")
  assert.equal(env.calls[0][2], "", "标题传空串")
  assert.equal(env.calls[0][3], "/x", "URL 用规范化后的路径")
})

test("navigateBack：浏览器里调到 window.history.back 且不抛错", function () {
  const env = makeBrowserSandbox()
  assert.doesNotThrow(function () { env.platform.navigateBack() })
  assert.equal(env.calls.length, 1, "只调一次 history 方法")
  assert.equal(env.calls[0][0], "back")
})

test("switchTab：浏览器里调到 window.history.replaceState 且不抛错", function () {
  const env = makeBrowserSandbox()
  assert.doesNotThrow(function () { env.platform.switchTab("/y") })
  assert.equal(env.calls.length, 1, "只调一次 history 方法")
  assert.equal(env.calls[0][0], "replaceState")
  assert.equal(env.calls[0][1].url, "/y", "state 要带 url")
  assert.equal(env.calls[0][2], "", "标题传空串")
  assert.equal(env.calls[0][3], "/y", "URL 用规范化后的路径")
})

test("navigateTo 兼容小程序形状：/pages/... 补 /workbench 前缀", function () {
  const env = makeBrowserSandbox()
  env.platform.navigateTo({ url: "/pages/tech/notes/index" })
  assert.equal(env.calls[0][0], "pushState")
  assert.equal(env.calls[0][1].url, "/workbench/pages/tech/notes/index")
  assert.equal(env.calls[0][3], "/workbench/pages/tech/notes/index")
})

test("源码层面护栏：platform.js 的代码行不得再出现 global. 前缀", function () {
  const src = fs.readFileSync(SRC, "utf8")
  // 浏览器里没有 global 标识符，代码里出现即 ReferenceError。
  // 注释里可以提到它（就是解释这个坑的那段中文说明），所以只看非注释行。
  const offenders = src.split(/\r?\n/).filter(function (line, i) {
    const text = line.trim()
    if (text.indexOf("//") === 0) return false
    if (text.indexOf("*") === 0) return false
    if (text.indexOf("/*") === 0) return false
    return /\bglobal\s*\./.test(text)
  })
  assert.deepEqual(offenders, [],
    "platform.js 代码里出现了 `global.` —— 浏览器没有该标识符，导航会抛 ReferenceError")
})
