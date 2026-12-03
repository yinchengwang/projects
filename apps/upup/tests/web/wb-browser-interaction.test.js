"use strict"
/**
 * wb-browser-interaction.test.js —— workbench 真实浏览器路径回归测试
 *
 * 为什么需要这一组：
 *   workbench 有过两个「Node 全绿、浏览器坏」的缺陷，且这类缺陷已复发两轮：
 *     1. loadPage 末尾多一次 draw() 把刚挂好功能类的容器整棵摘掉 → 首屏功能区全空；
 *     2. attach 的 setData 只写 state 不写 data → 表单填了读不到、保存存不进去。
 *   这两条在旧测试里只能靠一次性探针证据，没有已提交的测试守着。
 *
 * 形态照抄 b3-interaction.test.js：DOM / CJS 加载器 / 预载顺序全走真实 browser.js
 * 源码，只在 IIFE 内 boot() 前插一行探针把内部 loadPage 暴露出来，
 * 不手动补 render / draw / setData 绕过生命周期。
 *
 * 三条断言：
 *   ① 13 个接入页走完整 loadPage（onMount→onLoad→onShow）后，各页功能容器非空
 *      —— 锁「末尾多余 draw() 把挂载容器摘掉」的复发；
 *   ② tech/notes/detail 走真实 attach 的 setData 填表并保存，store 里出现该标题
 *      —— 锁「setData 只写 state 不写 data」的复发；
 *   ③ 切页后旧页功能实例归零 —— 锁「切页不调 onUnmount」的复发。
 *
 * 不使用 tests/web/wb-harness.js：它的 setData 与浏览器不同构（只写 data 不重绘），
 * 正是第 2 条要抓的那半条缝。
 */

const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("fs")
const path = require("path")
const vm = require("vm")

const CLIENT_ROOT = path.join(__dirname, "..", "..", "client")
const SHARED_ROOT = path.join(__dirname, "..", "..", "shared")

/**
 * 13 个接入功能类的页面路由及其功能容器 id。
 * 容器 id 取自各页 render() 里真实写死的 id（如 #wb-tech-notes、#wb-insights）。
 */
const ROUTES = [
  { route: "/workbench/pages/dashboard/index", ids: ["wb-todos", "wb-moods"] },
  { route: "/workbench/pages/profile/index", ids: ["wb-profile-settings"] },
  { route: "/workbench/pages/insights/index", ids: ["wb-insights"] },
  { route: "/workbench/pages/projects/index", ids: ["wb-projects"] },
  { route: "/workbench/pages/tech/notes/index", ids: ["wb-tech-notes"] },
  { route: "/workbench/pages/tech/snippets/index", ids: ["wb-tech-snippets"] },
  { route: "/workbench/pages/tech/interview/index", ids: ["wb-tech-interview"] },
  { route: "/workbench/pages/tech/resources/index", ids: ["wb-tech-resources"] },
  { route: "/workbench/pages/life/reading/index", ids: ["wb-life-reading"] },
  { route: "/workbench/pages/life/fitness/index", ids: ["wb-life-fitness"] },
  { route: "/workbench/pages/life/mood/index", ids: ["wb-life-mood"] },
  { route: "/workbench/pages/life/schedule/index", ids: ["wb-life-schedule"] },
  // 工具页 10 个容器常驻，但只有「当前选中」的工具才挂功能类（懒挂载），
  // 所以这条要先走一次真实 onOpen，见下方第一条断言里的注释。
  { route: "/workbench/pages/tools/index", ids: ["wb-tool-json-format"], openTool: "json" }
]

/** URL 路径 → 磁盘路径（/shared/* 在 apps/upup/shared，其余在 client） */
function toDisk (urlPath) {
  const clean = String(urlPath).split("?")[0]
  if (clean.indexOf("/shared/") === 0) return path.join(SHARED_ROOT, clean.slice("/shared/".length))
  return path.join(CLIENT_ROOT, clean.replace(/^\//, ""))
}

/** 最小 2d 上下文（canvas 功能类只调基础指令，不测像素） */
function makeCtx () {
  const noop = function () {}
  return {
    scale: noop, clearRect: noop, beginPath: noop, moveTo: noop, lineTo: noop, arc: noop,
    closePath: noop, fill: noop, stroke: noop, fillRect: noop, strokeRect: noop,
    save: noop, restore: noop, translate: noop, rotate: noop, quadraticCurveTo: noop,
    measureText: function () { return { width: 10 } }, fillText: noop, strokeText: noop,
    strokeStyle: "", fillStyle: "", lineWidth: 1, globalAlpha: 1, font: ""
  }
}

/** 最小 DOM 节点（children 用 HTMLCollection 形状，没有数组方法） */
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
  return {
    tagName: String(tag).toUpperCase(),
    get children () { return collection },
    attributes: {}, listeners: {}, style: {}, className: "", value: "", width: 0, height: 0,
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
    removeEventListener: function () {},
    getBoundingClientRect: function () { return { width: 320, height: 240, top: 0, left: 0 } },
    getContext: function () { return makeCtx() },
    focus: function () {}
  }
}

/**
 * 从 appMain 里按 id 找真实容器节点（与页面 __findFeatureBox 的选择器口径一致）。
 * @param {object} appMain
 * @param {string} id 不含 # 的 id
 * @returns {object|null}
 */
function findById (appMain, id) {
  const walk = function (node) {
    if (!node || !node.children) return null
    for (let i = 0; i < node.children.length; i++) {
      const child = node.children[i]
      if (child && child.attributes && child.attributes.id === id) return child
      const found = walk(child)
      if (found) return found
    }
    return null
  }
  return walk(appMain)
}

/**
 * 造一个真实 browser.js 沙箱。
 * appMain 自己实现 querySelector（按 id 递归查），页面 onMount 才拿得到功能容器。
 * @param {string} pathname 初始地址（决定 boot 首屏）
 */
function bootWorkbench (pathname) {
  const appMain = makeNode("main")
  appMain.querySelector = function (sel) {
    if (sel.charAt(0) !== "#") return null
    return findById(appMain, sel.slice(1))
  }

  const memory = new Map()
  const sandbox = {
    console: console,
    setTimeout: setTimeout, clearTimeout: clearTimeout,
    setInterval: setInterval, clearInterval: clearInterval,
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
    navigator: {}, devicePixelRatio: 2,
    location: { pathname: pathname, search: "" },
    history: { pushState: function () {}, replaceState: function () {}, back: function () {} },
    addEventListener: function () {},
    matchMedia: function () { return { matches: false, addEventListener: function () {} } },
    URLSearchParams: URLSearchParams,
    URL: { createObjectURL: function () { return "blob:stub" }, revokeObjectURL: function () {} },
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
      return Promise.resolve({
        ok: true, status: 200,
        text: function () { return Promise.resolve(text) },
        json: function () { return Promise.resolve(JSON.parse(text)) }
      })
    }
  }
  sandbox.window = sandbox
  sandbox.globalThis = sandbox
  sandbox.self = sandbox
  // shared/platform.js 的跳转走 `global.history`（Node 惯用名），vm 沙箱里补一个
  // global 别名，让定时器里的 navigateBack 不影响本测试关注的三条断言。
  // 真实浏览器没有这个别名（那是 platform.js 自身的历史遗留，另行记录，不在本测试范围）。
  sandbox.global = sandbox

  const context = vm.createContext(sandbox)
  const run = function (urlPath) {
    vm.runInContext(fs.readFileSync(toDisk(urlPath), "utf8"), context, { filename: urlPath })
  }

  run("/shared/ui.js")
  run("/shared/charts.js")
  run("/shared/platform.js")
  run("/cjs-loader.js")

  // 在 IIFE 内的 boot() 之前插探针，把内部 loadPage 暴露到 window；
  // 同时把每次成功挂载的当前页记到沙箱上，让测试能拿到真实页面实例。
  const browserSource = fs.readFileSync(toDisk("/workbench/browser.js"), "utf8")
  const bootAt = browserSource.lastIndexOf("\n  boot()")
  const probeSource = bootAt >= 0
    ? browserSource.slice(0, bootAt) + "\n  window.__loadPage = loadPage;\n" + browserSource.slice(bootAt)
    : browserSource + "\nwindow.__loadPage = loadPage\n"
  sandbox.__currentPage = null
  sandbox.__setCurrentPage = function (page) { sandbox.__currentPage = page }
  const pageProbeSource = probeSource.replace(
    "return currentPage\n",
    "if (window.__setCurrentPage) window.__setCurrentPage(currentPage); return currentPage\n"
  )
  vm.runInContext(pageProbeSource, context, { filename: "/workbench/browser.js" })

  return {
    appMain: appMain,
    sandbox: sandbox,
    loadPage: function (target) { return sandbox.__loadPage(target || pathname) },
    getPage: function () { return sandbox.__currentPage }
  }
}

/**
 * 轮询等条件成立（默认 5 秒上限）。
 * boot() 的 PRELOAD 链是串行的、约 50 个模块，固定 sleep 既不快也不稳；
 * 这里用「首屏挂载完成」这个真实信号代替。
 * @param {Function} predicate
 * @param {string} what 失败时的描述
 */
function waitFor (predicate, what) {
  const deadline = Date.now() + 5000
  return new Promise(function (resolve, reject) {
    const tick = function () {
      let ok = false
      try { ok = !!predicate() } catch (e) { ok = false }
      if (ok) { resolve(); return }
      if (Date.now() > deadline) { reject(new Error("等待超时：" + what)); return }
      setTimeout(tick, 5)
    }
    tick()
  })
}

/**
 * 起一个沙箱并等 boot 首屏挂载完成（等价于浏览器里所有预载 + 首屏 loadPage 都跑完）。
 * @param {string} pathname
 */
async function boot (pathname) {
  const ctx = bootWorkbench(pathname)
  await waitFor(function () { return ctx.getPage() !== null }, pathname + " 首屏挂载")
  return ctx
}

test("① 13 个接入页走完整 loadPage 后功能容器非空", async function () {
  for (const item of ROUTES) {
    const { appMain, loadPage, getPage } = await boot(item.route)

    // boot 首屏已由 PRELOAD 链自动 loadPage 过一次；这里再做一次显式 loadPage，
    // 覆盖「二次进入」这条真实路径（页面对象在 cjs-loader 里是单例）。
    // 全程不手动调 render / draw —— 容器里有没有内容，只取决于页面自己的生命周期。
    const page = await loadPage(item.route)
    assert.ok(page, item.route + " loadPage 应返回页面")
    assert.ok(getPage() === page, item.route + " 应能取到当前挂载页面")

    // 工具页是懒挂载：只有当前选中的工具才挂功能类，走一次真实点击。
    if (item.openTool) {
      page.onOpen({ currentTarget: { dataset: { id: item.openTool } } })
    }

    assert.ok(page.features && page.features.length >= 1,
      item.route + " 应挂上至少一个功能类（实际 " + (page.features ? page.features.length : "无") + "）")

    for (const id of item.ids) {
      const node = findById(appMain, id)
      assert.ok(node, item.route + " appMain 里应存在 #" + id + " 容器节点")
      assert.ok(node.children.length > 0,
        item.route + " 的 #" + id + " 容器内容不能为空（说明功能类被挂到了已被摘除的旧容器上）")
    }
  }
})

test("② tech/notes/detail 走真实 attach 的 setData 真填真存", async function () {
  const route = "/workbench/pages/tech/notes/detail"
  const { sandbox, loadPage } = await boot(route)
  const page = await loadPage(route)
  assert.ok(page, "笔记详情页应加载成功")

  // 用页面真实 attach 的 setData（browser.js 写 state 与 data 两份并重绘），
  // 与浏览器里输入框触发的事件路径完全一致。
  const title = "浏览器路径回归测试标题"
  const content = "正文内容，用于验证 setData 同步推进 state 与 data。"
  page.onTitle({ detail: { value: title } })
  page.onContent({ detail: { value: content } })
  // onSave 读的是 this.data.formTitle / this.data.content ——
  // 只写 state 的 setData 会让它判空后直接 showToast 返回，一条都存不进去。
  page.onSave()

  const stores = await sandbox.CJS.load("/shared/workbench/stores.js")
  const titles = stores.techNotes.getAll().map(function (n) { return n.title })
  assert.ok(titles.indexOf(title) >= 0, "笔记应真的写进 store，实际标题列表：" + titles.join(" / "))
})

test("③ 切页后旧页功能实例归零（说明 onUnmount 被调用）", async function () {
  const first = "/workbench/pages/dashboard/index"
  const second = "/workbench/pages/insights/index"
  const { loadPage } = await boot(first)

  const oldPage = await loadPage(first)
  assert.ok(oldPage.features && oldPage.features.length >= 1,
    "第一页应挂上功能类（待办 + 心情共 2 个）")

  const newPage = await loadPage(second)
  assert.notStrictEqual(newPage, oldPage, "第二页应是另一个页面实例")
  assert.equal(oldPage.features.length, 0,
    "切页必须调用旧页 onUnmount，旧页功能实例应被清空（否则定时器 / 事件监听会越积越多）")
  assert.ok(newPage.features && newPage.features.length >= 1, "新页应挂上自己的功能类")
})
