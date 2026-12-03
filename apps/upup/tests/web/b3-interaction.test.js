"use strict"
/**
 * b3-interaction.test.js —— B3（trip / games / aitimer）接入功能类后的补充断言
 *
 * 旧 games-view / trip-view / aitimer-view / trip-games-boot / aitimer-boot 一字未改，
 * 这里只补两条：
 *   1. 走**带真实 querySelector 的 appMain + 完整 loadPage**（attach → onMount，
 *      已删末尾 draw）时，9 个改造页必须挂上功能类（features.length === 1）、
 *      容器节点真实存在于 appMain，且 boot 首屏 / 显式 loadPage 后文本非空 ——
 *      防止「旧 render 无 id → __findFeatureBox 找不到容器 → 功能类从未挂载，
 *      首屏非空只是旧 render 的假象」回归。
 *   2. dom-stub 手动造容器下，页面能挂上功能类，setData 整树重挂后实例数不增、
 *      onUnmount 能清空（重挂 / 卸载补充）。
 *
 * 沙箱按 trip-games-boot.test.js / aitimer-boot.test.js 同款搭建：DOM / CJS /
 * 预载顺序全走真实 browser.js 源码；仅在 IIFE 内的 boot() 前插一行探针把内部
 * loadPage 暴露到 window，不手动调 render/setData 绕过。
 *
 * 第二条断言沿用 kh-interaction.test.js 的 dom-stub 同款路径：容器节点无 id，
 * 手动委托 root.querySelector 到按 id 注册的桩节点，验证功能类挂载与重挂。
 */

const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("fs")
const path = require("path")
const vm = require("vm")

const CLIENT_ROOT = path.join(__dirname, "..", "..", "client")
const SHARED_ROOT = path.join(__dirname, "..", "..", "shared")

/** 改造页（9 个）：浏览器路径下必须挂上功能类（features.length === 1） */
const MODULES = {
  trip: ["index", "new-trip", "detail"],
  games: ["snake", "sudoku", "match3", "leaderboard"],
  aitimer: ["series", "doc"]
}

/** 首屏额外覆盖的三个保留页（同样应非空，但不要求挂功能类） */
const EXTRA_ROUTES = {
  games: ["index", "history"],
  aitimer: ["index"]
}

/** 模块对应的功能容器 id（以页面 __findFeatureBox 的真实选择器为准） */
const FEATURE_IDS = {
  trip: "trip-feature-root",
  games: "gm-feature-root",
  aitimer: "at-feature-root"
}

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
 * 从 appMain 里按 id 找真实容器节点（与 bootModule 的 querySelector 同款遍历）。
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
 * 真实 browser.js 沙箱；带 querySelector 时为 appMain 加按 id 查找能力。
 * @param {string} module trip / games / aitimer
 * @param {string} route 模块内路由（不带 .js）
 * @param {boolean} withSelector appMain 是否支持 querySelector
 */
function bootModule (module, route, withSelector) {
  const appMain = makeNode("main")
  if (withSelector) {
    appMain.querySelector = function (sel) {
      if (sel.charAt(0) !== "#") return null
      const id = sel.slice(1)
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
    location: { pathname: "/" + module + "/pages/" + route, search: "" },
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

  const context = vm.createContext(sandbox)
  const run = function (urlPath) {
    vm.runInContext(fs.readFileSync(toDisk(urlPath), "utf8"), context, { filename: urlPath })
  }

  run("/shared/ui.js")
  run("/shared/charts.js")
  run("/shared/platform.js")
  run("/cjs-loader.js")

  // 在 IIFE 内的 boot() 之前插探针，把内部 loadPage 暴露到 window。
  const browserSource = fs.readFileSync(toDisk("/" + module + "/browser.js"), "utf8")
  const bootMarker = "\n  boot()"
  const bootAt = browserSource.lastIndexOf(bootMarker)
  const probeSource = bootAt >= 0
    ? browserSource.slice(0, bootAt) + "\n  window.__loadPage = loadPage;\n" + browserSource.slice(bootAt)
    : browserSource + "\nwindow.__loadPage = loadPage\n"
  // 插桩：每次 loadPage 成功后记录 currentPage，让测试拿到真正挂载的实例。
  sandbox.__browserCurrentPage = null
  sandbox.__setBrowserCurrentPage = function (page) { sandbox.__browserCurrentPage = page }
  const pageProbeSource = probeSource.replace(
    "return currentPage\n",
    "if (window.__setBrowserCurrentPage) window.__setBrowserCurrentPage(currentPage); return currentPage\n"
  )
  vm.runInContext(pageProbeSource, context, { filename: "/" + module + "/browser.js" })

  function loadPage () { return sandbox.__loadPage("/" + module + "/pages/" + route) }

  return {
    appMain: appMain,
    loadPage: loadPage,
    sandbox: sandbox,
    getPage: function () { return sandbox.__browserCurrentPage }
  }
}

/** 等 boot() 的 PRELOAD 链跑完，再手动 loadPage 目标页 */
function settle () {
  return new Promise(function (resolve) { setTimeout(resolve, 400) })
}

test("真实 querySelector + loadPage 下 9 个改造页均挂上唯一功能类", async function () {
  for (const module of Object.keys(MODULES)) {
    for (const route of MODULES[module]) {
      const { appMain, loadPage, getPage } = bootModule(module, route, true)
      await settle()
      const page = await loadPage()
      assert.ok(page, module + "/" + route + " loadPage 应返回页面")

      // boot() 首屏由 PRELOAD 链自动 loadPage；再做一次显式 loadPage 覆盖重挂路径。
      // 两轮都必须：features 恰好 1 个、容器真实存在、首屏文本非空且不是加载失败。
      for (let round = 0; round < 2; round++) {
        const loaded = getPage()
        assert.ok(loaded, module + "/" + route + " 应能取到当前挂载页面")
        assert.equal(loaded.features.length, 1, module + "/" + route + " features 应恰好挂上 1 个功能类")
        const box = findById(appMain, FEATURE_IDS[module])
        assert.ok(box, module + "/" + route + " appMain 应存在 #" + FEATURE_IDS[module] + " 真实容器")
        const text = appMain.textContent || ""
        assert.ok(text.length > 0, module + "/" + route + " 首屏文本应非空（子节点 " + appMain.children.length + "）")
        assert.ok(text.indexOf("模块加载失败") < 0, module + "/" + route + " 不应显示加载失败")
        if (round === 0) await loadPage()
      }
    }
  }
})

test("保留页首屏仍非空", async function () {
  for (const module of Object.keys(EXTRA_ROUTES)) {
    for (const route of EXTRA_ROUTES[module]) {
      const { appMain, loadPage } = bootModule(module, route, true)
      await settle()
      const page = await loadPage()
      assert.ok(page, module + "/" + route + " loadPage 应返回页面")
      const text = appMain.textContent || ""
      assert.ok(text.length > 0, module + "/" + route + " boot 首屏文本应非空")
      assert.ok(text.indexOf("模块加载失败") < 0, module + "/" + route + " boot 首屏不应显示加载失败")
    }
  }
})

test("改造页在真实容器下挂上功能类，setData 整树重挂后实例数不增", function () {
  // 与 kh-interaction.test.js 同款：dom-stub 的节点没有 querySelector，
  // 手动委托 document.querySelector（按已注册的 id 找容器）。
  const dom = require("./dom-stub.js")
  dom.install()
  require("./wb-stub.js").installLocalStorage()
  if (typeof global.history === "undefined") {
    global.history = { pushState: function () {}, replaceState: function () {}, back: function () {} }
  }

  const cases = [
    ["trip", "trip", "index"],
    ["trip", "trip", "new-trip"],
    ["trip", "trip", "detail"],
    ["games", "games", "snake"],
    ["games", "games", "sudoku"],
    ["games", "games", "match3"],
    ["games", "games", "leaderboard"],
    ["aitimer", "aitimer", "series"],
    ["aitimer", "aitimer", "doc"]
  ]
  const hooks = { trip: "__TRIP_PAGE__", games: "__GAMES_PAGE__", aitimer: "__AITIMER_PAGE__" }

  cases.forEach(function (entry) {
    const module = entry[0]
    const route = entry[2]
    const hook = hooks[module]
    const abs = path.join(CLIENT_ROOT, module, "pages", route + ".js")
    delete require.cache[require.resolve(abs)]
    let config = null
    global[hook] = function (o) { config = o }
    try {
      require(abs)
    } finally {
      delete global[hook]
    }
    assert.ok(config, module + "/" + route + " 应导出页面配置")

    const page = {}
    Object.keys(config).forEach(function (k) { page[k] = config[k] })
    page.data = JSON.parse(JSON.stringify(config.data || {}))
    page.state = Object.assign({}, page.data)
    page.setData = function (patch) {
      Object.keys(patch || {}).forEach(function (key) {
        page.data[key] = patch[key]
        page.state[key] = patch[key]
      })
    }

    const root = global.document.createElement("div")
    root.querySelector = function (selector) {
      if (selector === "#trip-feature-root" || selector === "#gm-feature-root" || selector === "#at-feature-root") {
        return global.document.querySelector("#feature-box")
      }
      return global.document.querySelector(selector)
    }
    // 浏览器路径下 render 只输出空容器，容器没有 id：让桩按 class 也认得出来。
    const container = page.render(page.state)
    container.setAttribute("id", "feature-box")
    root.appendChild(container)
    page.onMount(root)

    assert.ok(page.features && page.features.length >= 1, module + "/" + route + " 应挂上功能类")
    const before = page.features.length
    page.setData({ __probe: 1 })
    assert.equal(page.features.length, before, module + "/" + route + " 重挂后实例数不应增长")
    page.onUnmount()
    assert.equal(page.features.length, 0, module + "/" + route + " 卸载后实例应清空")
  })
})
