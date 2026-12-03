"use strict"
/**
 * kh-interaction.test.js —— knowledge 页面交互断言（补充层）
 *
 * 旧 kh-view / kh-pages 只验证「渲染出元素、事件方法改 data」，这里补两层：
 *   1. dom-stub 桩路径：root 无 querySelector → features 为空 → 验证页面薄包装
 *      与 stores 兜底快照（Task 10 已批准的裁决范式，不强行断言 feature.core）。
 *   2. 浏览器路径：造带 querySelector 的 root → onMount 挂上功能类 → setData
 *      整树重挂后实例数不增（验证 remounting 守卫与幂等包装）。
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("fs")
const path = require("path")
const vm = require("vm")

const dom = require("./dom-stub.js")
dom.install()
const h = require("./kh-harness.js")
const stub = require("./kh-stub.js")
stub.installLocalStorage()

const stores = require("../../shared/knowledge/stores.js")
const seedData = require("../../shared/knowledge/seed-data.js")

const CLIENT_ROOT = path.join(__dirname, "..", "..", "client")
const SHARED_ROOT = path.join(__dirname, "..", "..", "shared")

/** 10 个改造页路由 */
const FEATURE_PAGES = [
  "pages/learn/quiz/index",
  "pages/learn/review/index",
  "pages/knowledge/graph/index",
  "pages/knowledge/radar/index",
  "pages/knowledge/excerpt/index",
  "pages/plan/five-year/index",
  "pages/plan/roadmap/index",
  "pages/interview/bank/index",
  "pages/interview/tracker/index",
  "pages/interview/mock/index"
]

/**
 * URL 路径 → 磁盘路径（与 kh-boot.test.js 同款）。
 * @param {string} urlPath
 */
function toDisk (urlPath) {
  const clean = String(urlPath).split("?")[0]
  if (clean.indexOf("/shared/") === 0) return path.join(SHARED_ROOT, clean.slice("/shared/".length))
  return path.join(CLIENT_ROOT, clean.replace(/^\//, ""))
}

/** 最小 2d 上下文 */
function makeCtx () {
  const noop = function () {}
  return {
    scale: noop, clearRect: noop, beginPath: noop, moveTo: noop, lineTo: noop, arc: noop,
    closePath: noop, fill: noop, stroke: noop,
    strokeStyle: "", fillStyle: "", lineWidth: 1, globalAlpha: 1
  }
}

/** 与 kh-boot.test.js 同款最小 DOM 节点 */
function makeNode (tag) {
  const kids = []
  const BLOCKED = { pop: 1, push: 1, shift: 1, unshift: 1, splice: 1, indexOf: 1, map: 1, forEach: 1, filter: 1 }
  const collection = new Proxy(kids, {
    get: function (target, prop) {
      if (prop === "item") return function (i) { return kids[i] === undefined ? null : kids[i] }
      if (typeof prop === "string" && BLOCKED[prop]) return undefined
      return target[prop]
    }
  })
  const node = {
    tagName: String(tag).toUpperCase(),
    get children () { return collection },
    attributes: {},
    listeners: {},
    style: {},
    className: "",
    _text: "",
    get textContent () {
      return kids.length ? kids.map(function (c) { return c.textContent }).join("") : this._text
    },
    set textContent (v) { kids.length = 0; this._text = String(v) },
    appendChild: function (child) { kids.push(child); return child },
    removeChild: function (child) {
      const i = kids.indexOf(child)
      if (i >= 0) kids.splice(i, 1)
      return child
    },
    setAttribute: function (k, v) { this.attributes[k] = String(v) },
    getAttribute: function (k) { return this.attributes[k] === undefined ? null : this.attributes[k] },
    addEventListener: function (type, fn) {
      if (!this.listeners[type]) this.listeners[type] = []
      this.listeners[type].push(fn)
    },
    getBoundingClientRect: function () { return { width: 320, height: 240, top: 0, left: 0 } },
    getContext: function () { return makeCtx() }
  }
  return node
}

/**
 * 启动 knowledge 模块拿到 CJS，随后经由真实 browser.js 的 loadPage 路径
 * （attach → onMount → 断言）验证首屏非空。
 *
 * loadPage 不是导出函数，这里在沙箱里补一段探针把真实 loadPage 调用暴露到
 * window；DOM / CJS / 预载顺序全部走真实源码，不手动调 render/setData。
 */
function bootForFirstScreen (route) {
  const appMain = makeNode("main")
  const memory = new Map()
  const sandbox = {
    console: console,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    setInterval: setInterval,
    clearInterval: clearInterval,
    document: {
      body: makeNode("body"),
      documentElement: makeNode("html"),
      createElement: makeNode,
      createTextNode: function (t) { return { tagName: "#text", children: [], textContent: String(t) } },
      getElementById: function (id) { return id === "app-main" ? appMain : null },
      querySelector: function () { return null },
      addEventListener: function () {}
    },
    localStorage: {
      getItem: function (k) { return memory.has(k) ? memory.get(k) : null },
      setItem: function (k, v) { memory.set(k, String(v)) },
      removeItem: function (k) { memory.delete(k) },
      clear: function () { memory.clear() },
      key: function (i) { const keys = Array.from(memory.keys()); return i < keys.length ? keys[i] : null },
      get length () { return memory.size }
    },
    navigator: {},
    devicePixelRatio: 2,
    location: { pathname: "/knowledge/" + route },
    history: { pushState: function () {}, replaceState: function () {}, back: function () {} },
    addEventListener: function () {},
    matchMedia: function () { return { matches: false, addEventListener: function () {} } },
    URLSearchParams: URLSearchParams,
    JSON: JSON, Date: Date, Math: Math, Promise: Promise, Map: Map, Set: Set,
    Object: Object, Array: Array, String: String, Number: Number, Boolean: Boolean,
    RegExp: RegExp, Error: Error, isNaN: isNaN, parseInt: parseInt, parseFloat: parseFloat,
    encodeURIComponent: encodeURIComponent, decodeURIComponent: decodeURIComponent,
    fetch: function (url) {
      const abs = toDisk(url)
      if (!fs.existsSync(abs)) {
        return Promise.resolve({ ok: false, status: 404, text: function () { return Promise.resolve("") } })
      }
      const text = fs.readFileSync(abs, "utf8")
      return Promise.resolve({ ok: true, status: 200, text: function () { return Promise.resolve(text) } })
    }
  }
  sandbox.window = sandbox
  sandbox.globalThis = sandbox
  sandbox.self = sandbox

  const context = vm.createContext(sandbox)
  const run = function (urlPath) {
    vm.runInContext(fs.readFileSync(toDisk(urlPath), "utf8"), context, { filename: urlPath })
  }
  run("/shared/ui.js")
  run("/shared/charts.js")
  run("/shared/platform.js")
  run("/cjs-loader.js")
  // 真实 browser.js 源码，末尾追加探针把内部 loadPage 暴露出来。
  const browserSource = fs.readFileSync(toDisk("/knowledge/browser.js"), "utf8")
  // 在 IIFE 内的 boot() 之前插入探针，把内部 loadPage 暴露到 window。
  const bootMarker = "\n  boot()"
  const bootAt = browserSource.lastIndexOf(bootMarker)
  const browserProbe = bootAt >= 0
    ? browserSource.slice(0, bootAt) + "\n  window.__loadPage = loadPage" + browserSource.slice(bootAt)
    : browserSource + "\nwindow.__loadPage = loadPage\n"
  vm.runInContext(browserProbe, context, { filename: "/knowledge/browser.js" })

  return {
    appMain: appMain,
    loadPage: function () {
      // 与浏览器一致：location.pathname 是页面模块路径（带 .js），loadPage 内部剥后缀。
      return sandbox.__loadPage("/knowledge/" + route + ".js")
    }
  }
}

test("真实 loadPage 流程下 10 个改造页首屏非空", async function () {
  for (const route of FEATURE_PAGES) {
    // boot() 自身也会 loadPage 首页，这里等其预载链跑完再调用探针加载目标页。
    const { appMain, loadPage } = bootForFirstScreen(route)
    await new Promise(function (resolve) { setTimeout(resolve, 150) })
    await loadPage()
    const text = appMain.textContent || ""
    assert.ok(text.length > 0, route + " 首屏文本应非空（顶层子节点 " + appMain.children.length + "）")
    assert.equal(text.indexOf("模块加载失败"), -1, route + " 首屏不应显示加载失败")
    assert.ok(appMain.children.length > 0, route + " 首屏应有渲染节点")
  }
})

test("quiz 薄包装答错一题，错题本长度 +1", function () {
  const beforeIds = stores.quizzes.getWrongBook().map(function (w) { return w.questionId })
  const choice = seedData.QUIZ_BANK.filter(function (q) {
    return q.type === "选择题" && Array.isArray(q.options) && q.options.length > 1 && beforeIds.indexOf(q.id) < 0
  })[0]
  assert.ok(choice, "题库应有一道未答错过的选择题")

  const page = h.createPage("pages/learn/quiz/index")
  page.onMount(global.document.createElement("div"))
  // 桩下无容器：features 为空，data 快照来自 stores。
  assert.equal(page.features.length, 0)
  assert.ok(page.data.plan && page.data.plan.total > 0, "今日计划快照应来自 stores")

  const before = stores.quizzes.getWrongBook().length
  const right = String(choice.answer).charAt(0)
  const wrong = right === "A" ? "B" : "A"

  h.tap(page, "onAnswerOne", { id: choice.id })
  assert.equal(page.data.mode, "quiz")
  assert.ok(page.data.options.length > 0, "选项应渲染到 data 快照")
  h.tap(page, "onPickOption", { letter: wrong })
  page.onSubmit()
  assert.equal(stores.quizzes.getWrongBook().length, before + 1, "错题本应 +1")
})

test("quiz 浏览器路径挂上功能类，setData 重挂不累加", function () {
  const page = h.createPage("pages/learn/quiz/index")
  const root = global.document.createElement("div")
  // dom-stub 的节点没有 querySelector，手动委托 document.querySelector。
  root.querySelector = function (selector) { return global.document.querySelector(selector) }

  page.onLoad()
  page.state = Object.assign({}, page.data)
  root.appendChild(page.render(page.state))
  page.onMount(root)

  assert.ok(page.features.length >= 1, "quiz 页应挂上题库功能")
  const feature = page.features[0]
  assert.equal(typeof feature.core.answer, "function")
  const mountedCount = page.features.length
  page.setData({ query: "abc" })
  assert.equal(page.features.length, mountedCount, "setData 触发重挂后实例数不应增长")
})
