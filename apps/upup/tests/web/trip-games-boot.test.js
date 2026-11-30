"use strict"
/**
 * trip-games-boot.test.js —— 在 Node 里模拟浏览器启动 trip 与 games 模块
 *
 * 与 wb-boot / kh-boot 同一目的：Node 单测走原生 require，绕过了 cjs-loader；
 * 浏览器里页面模块的 require() 只能拿到「已预载」的模块。这一组补那条接缝。
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")

const WEB = path.join(__dirname, "..", "..", "client")
const SHARED = path.join(__dirname, "..", "..", "shared")

/**
 * URL 路径 → 磁盘路径。
 * @param {string} urlPath
 * @returns {string}
 */
function toDisk (urlPath) {
  const clean = String(urlPath).split("?")[0]
  if (clean.indexOf("/shared/") === 0) return path.join(SHARED, clean.slice("/shared/".length))
  return path.join(WEB, clean.replace(/^\//, ""))
}

/** 最小 2d 上下文 */
function makeCtx () {
  const noop = function () {}
  return {
    scale: noop, clearRect: noop, beginPath: noop, moveTo: noop, lineTo: noop, arc: noop,
    closePath: noop, fill: noop, stroke: noop, fillRect: noop, strokeRect: noop,
    save: noop, restore: noop, translate: noop, rotate: noop,
    measureText: function () { return { width: 10 } },
    fillText: noop, strokeText: noop,
    strokeStyle: "", fillStyle: "", lineWidth: 1, globalAlpha: 1, font: ""
  }
}

/** 最小 DOM 节点 */
function makeNode (tag) {
  // children 模仿浏览器的 HTMLCollection：支持下标与 item()，
  // 但没有 push / pop / splice —— 这样「在 children 上直接调 pop()」会在测试里就暴露。
  const kids = []
  const BLOCKED = { pop: 1, push: 1, shift: 1, unshift: 1, splice: 1, indexOf: 1, map: 1, forEach: 1, filter: 1 }
  const collection = new Proxy(kids, {
    get: function (target, prop) {
      if (prop === "item") return function (i) { return kids[i] === undefined ? null : kids[i] }
      // 数字下标与 length 放行；数组方法一律返回 undefined，
      // 让 children.pop() 在测试里就是 TypeError，与真实浏览器一致。
      if (typeof prop === "string" && BLOCKED[prop]) return undefined
      return target[prop]
    }
  })
  const node = {
    tagName: String(tag).toUpperCase(),
    get children () { return collection },
    _kids: kids,
    attributes: {},
    listeners: {},
    style: {},
    className: "",
    value: "",
    width: 0,
    height: 0,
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
    getBoundingClientRect: function () { return { width: 320, height: 320, top: 0, left: 0 } },
    getContext: function () { return makeCtx() },
    focus: function () {}
  }
  return node
}

/**
 * 沙箱里的假接口数据。
 *
 * 排行榜页与历史记录页的 refresh() 会真的 fetch /api/games/...，
 * 沙箱里没有真服务端，所以这里造一份固定数据，
 * 让「有数据的分支」也能被跑到 —— 页面模块加载时不会触发 refresh，
 * 只有显式调 refresh() 才会走到 require("shared/games/api.js") 那条路。
 */
const API_RESPONSES = {
  "/api/games/scores": {
    ok: true,
    scores: [
      { id: 1, game: "snake", score: 300, level: 3, durationMs: 65000, playedAt: 1767586080000 },
      { id: 2, game: "snake", score: 300, level: 2, durationMs: 61000, playedAt: 1767586000000 },
      { id: 3, game: "snake", score: 200, level: 1, durationMs: 55000, playedAt: 1767585900000 }
    ]
  },
  "/api/games/scores/stats": {
    ok: true,
    stats: { game: "snake", best: 300, plays: 3, avg: 266, rank: 1 }
  },
  "/api/games/history": {
    ok: true,
    history: [
      { id: 1, game: "snake", score: 300, level: 3, durationMs: 65000, playedAt: 1767586080000 },
      { id: 2, game: "game2048", score: 128, level: 2, durationMs: 3725000, playedAt: 1767585900000 }
    ]
  }
}

/**
 * 判断 URL 是不是沙箱要伪造的接口路径。
 * @param {string} url
 * @returns {object|null} 对应的响应体，null 表示不是接口路径
 */
function apiResponseFor (url) {
  const clean = String(url).split("?")[0]
  const keys = Object.keys(API_RESPONSES)
  for (let i = 0; i < keys.length; i++) {
    if (clean === keys[i]) return API_RESPONSES[keys[i]]
  }
  return null
}

/**
 * 造浏览器沙箱并执行模块入口。
 * @param {string} module "trip" 或 "games"
 * @param {string} pathname 初始地址
 * @returns {object} { sandbox, appMain }
 */
function bootModule (module, pathname) {
  const appMain = makeNode("main")
  const body = makeNode("body")

  const documentStub = {
    body: body,
    documentElement: makeNode("html"),
    createElement: makeNode,
    createTextNode: function (t) { return { tagName: "#text", children: [], textContent: String(t) } },
    getElementById: function (id) { return id === "app-main" ? appMain : null },
    querySelector: function () { return null },
    addEventListener: function () {}
  }

  const memory = new Map()
  const localStorageStub = {
    getItem: function (k) { return memory.has(k) ? memory.get(k) : null },
    setItem: function (k, v) { memory.set(k, String(v)) },
    removeItem: function (k) { memory.delete(k) },
    clear: function () { memory.clear() },
    key: function (i) { const keys = Array.from(memory.keys()); return i < keys.length ? keys[i] : null },
    get length () { return memory.size }
  }

  const sandbox = {
    console: console,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    setInterval: setInterval,
    clearInterval: clearInterval,
    document: documentStub,
    localStorage: localStorageStub,
    navigator: {},
    devicePixelRatio: 2,
    location: { pathname: pathname, search: "" },
    history: { pushState: function () {}, replaceState: function () {}, back: function () {} },
    addEventListener: function () {},
    matchMedia: function () { return { matches: false, addEventListener: function () {} } },
    URLSearchParams: URLSearchParams,
    URL: { createObjectURL: function () { return "blob:stub" }, revokeObjectURL: function () {} },
    JSON: JSON,
    Date: Date,
    Math: Math,
    Promise: Promise,
    Map: Map,
    Set: Set,
    Object: Object,
    Array: Array,
    String: String,
    Number: Number,
    Boolean: Boolean,
    RegExp: RegExp,
    Error: Error,
    isNaN: isNaN,
    parseInt: parseInt,
    parseFloat: parseFloat,
    encodeURIComponent: encodeURIComponent,
    decodeURIComponent: decodeURIComponent,
    fetch: function (url) {
      // 接口路径走假数据：/api/games/... 在磁盘上没有对应文件，
      // 不特判的话必然 404，页面的「有数据」分支永远跑不到。
      const apiBody = apiResponseFor(url)
      if (apiBody) {
        const body = JSON.stringify(apiBody)
        return Promise.resolve({
          ok: true,
          status: 200,
          text: function () { return Promise.resolve(body) },
          json: function () { return Promise.resolve(JSON.parse(body)) }
        })
      }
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
  run("/" + module + "/browser.js")

  return { sandbox: sandbox, appMain: appMain }
}

/** trip 的 3 个页面 */
const TRIP_PAGES = ["index", "new-trip", "detail"]

/** games 的 7 个页面 */
const GAMES_PAGES = ["index", "snake", "game2048", "sudoku", "match3", "leaderboard", "history"]

test("trip：预载链能让首页挂载出内容", function () {
  const { appMain } = bootModule("trip", "/trip/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    const text = appMain.textContent
    assert.ok(text.indexOf("模块加载失败") < 0, "预载链失败：" + text.slice(0, 300))
    assert.ok(text.length > 0, "首页应渲染出内容")
    assert.ok(text.indexOf("undefined") < 0, "含 undefined：" + text.slice(0, 200))
  })
})

test("trip：3 个页面模块都能经 cjs-loader 加载并渲染", function () {
  const { sandbox } = bootModule("trip", "/trip/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    assert.ok(sandbox.CJS, "cjs-loader 应挂到 window.CJS")
    return TRIP_PAGES.reduce(function (chain, name) {
      return chain.then(function () {
        return sandbox.CJS.load("/trip/pages/" + name + ".js").then(function (page) {
          assert.strictEqual(typeof page.render, "function", name + " 应有 render()")
          page.data = JSON.parse(JSON.stringify(page.data || {}))
          page.state = Object.assign({}, page.data)
          const node = page.render(page.state)
          assert.ok(node, name + " 的 render 应返回节点")
          const text = node.textContent
          assert.ok(text.indexOf("undefined") < 0, name + " 含 undefined：" + text.slice(0, 120))
          assert.ok(text.indexOf("NaN") < 0, name + " 含 NaN：" + text.slice(0, 120))
        })
      })
    }, Promise.resolve())
  })
})

test("games：预载链能让首页挂载出内容", function () {
  const { appMain } = bootModule("games", "/games/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    const text = appMain.textContent
    assert.ok(text.indexOf("模块加载失败") < 0, "预载链失败：" + text.slice(0, 300))
    assert.ok(text.length > 0, "首页应渲染出内容")
    assert.ok(text.indexOf("undefined") < 0, "含 undefined：" + text.slice(0, 200))
  })
})

test("games：7 个页面模块都能经 cjs-loader 加载并渲染", function () {
  const { sandbox } = bootModule("games", "/games/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    assert.ok(sandbox.CJS, "cjs-loader 应挂到 window.CJS")
    return GAMES_PAGES.reduce(function (chain, name) {
      return chain.then(function () {
        return sandbox.CJS.load("/games/pages/" + name + ".js").then(function (page) {
          assert.strictEqual(typeof page.render, "function", name + " 应有 render()")
          page.data = JSON.parse(JSON.stringify(page.data || {}))
          page.state = Object.assign({}, page.data)
          const node = page.render(page.state)
          assert.ok(node, name + " 的 render 应返回节点")
          const text = node.textContent
          assert.ok(text.indexOf("undefined") < 0, name + " 含 undefined：" + text.slice(0, 120))
          assert.ok(text.indexOf("NaN") < 0, name + " 含 NaN：" + text.slice(0, 120))
        })
      })
    }, Promise.resolve())
  })
})

/**
 * 给页面实例补上 setData（与 browser.js 的 attach 一致）。
 * @param {object} page
 */
function attachSetData (page) {
  page.setData = function (patch) {
    Object.keys(patch || {}).forEach(function (key) {
      page.state[key] = patch[key]
    })
  }
}

test("games：排行榜页 refresh 后真的拉到数据（守住 PRELOAD 里的 api.js）", function () {
  const { sandbox } = bootModule("games", "/games/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    return sandbox.CJS.load("/games/pages/leaderboard.js").then(function (page) {
      page.state = Object.assign({}, page.data)
      attachSetData(page)
      // refresh 内部 require("shared/games/api.js")：
      // 若 PRELOAD 漏了它，浏览器侧的同步 require 会抛「同步 require 拿到未加载的模块」
      return page.refresh().then(function () {
        assert.strictEqual(page.state.scores.length, 3, "应拉到 3 条成绩")
        assert.strictEqual(page.state.scores[0].score, 300)
        assert.strictEqual(page.state.stats.best, 300)
        assert.strictEqual(page.state.loading, false, "拉完后不该还在 loading")
        const text = page.render(page.state).textContent
        assert.ok(text.indexOf("300") >= 0, "应渲染出分数：" + text.slice(0, 200))
        assert.ok(text.indexOf("游戏数据") < 0, "不应有报错文案")
      })
    })
  })
})

test("games：历史页 refresh 后真的拉到数据（守住 PRELOAD 里的 api.js）", function () {
  const { sandbox } = bootModule("games", "/games/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    return sandbox.CJS.load("/games/pages/history.js").then(function (page) {
      page.state = Object.assign({}, page.data)
      attachSetData(page)
      return page.refresh().then(function () {
        assert.strictEqual(page.state.history.length, 2, "应拉到 2 条历史")
        assert.strictEqual(page.state.history[0].score, 300)
        assert.strictEqual(page.state.loading, false, "拉完后不该还在 loading")
        const text = page.render(page.state).textContent
        assert.ok(text.indexOf("300") >= 0, "应渲染出分数：" + text.slice(0, 200))
        assert.ok(text.indexOf("2048") >= 0, "应渲染出中文游戏名：" + text.slice(0, 200))
      })
    })
  })
})

test("games：排行榜页刷新失败时不炸页且 loading 归位", function () {
  const { sandbox } = bootModule("games", "/games/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    return sandbox.CJS.load("/games/pages/leaderboard.js").then(function (page) {
      page.state = Object.assign({}, page.data)
      attachSetData(page)
      // 把 fetch 换成必失败的版本，走 catch 分支
      sandbox.fetch = function () {
        return Promise.resolve({ ok: false, status: 500, text: function () { return Promise.resolve("") } })
      }
      return page.refresh().then(function () {
        assert.strictEqual(page.state.loading, false, "失败后 loading 应归位")
        assert.strictEqual(page.state.scores.length, 0)
        const text = page.render(page.state).textContent
        assert.ok(text.indexOf("NaN") < 0, "失败态不应出现 NaN：" + text.slice(0, 200))
      })
    })
  })
})

/**
 * 沙箱里的 fetch 只认磁盘上的静态文件，/api/games/scores 的 POST 会 404。
 *
 * 结算路径要真的走到 api.saveScore，才说明「成绩写进去了」。
 * 这里把 POST /api/games/scores 换成成功响应，并记录收到的 payload。
 *
 * @param {object} sandbox 浏览器沙箱
 * @param {Array} posted 收到的 payload 会被 push 进来
 */
function stubSaveScoreApi (sandbox, posted) {
  const realFetch = sandbox.fetch
  sandbox.fetch = function (url, opts) {
    const method = (opts && opts.method) || "GET"
    const clean = String(url).split("?")[0]
    if (method === "POST" && clean === "/api/games/scores") {
      let body = {}
      try { body = JSON.parse((opts && opts.body) || "{}") } catch (e) { body = {} }
      posted.push(body)
      const text = JSON.stringify({ ok: true, id: 1, rank: 1, isBest: false, score: body.score })
      return Promise.resolve({
        ok: true,
        status: 200,
        text: function () { return Promise.resolve(text) },
        json: function () { return Promise.resolve(JSON.parse(text)) }
      })
    }
    return realFetch(url, opts)
  }
}

test("games：贪吃蛇结算在浏览器加载链下不抛异常（守住 PRELOAD 里的 scoring.js）", function () {
  const { sandbox } = bootModule("games", "/games/pages/index")
  return new Promise(function (resolve) { setTimeout(resolve, 500) }).then(function () {
    return sandbox.CJS.load("/games/pages/snake.js").then(function (page) {
      page.state = Object.assign({}, page.data)
      attachSetData(page)
      const posted = []
      stubSaveScoreApi(sandbox, posted)
      page.onMount()
      page.onStart()
      page.__game.score = 40
      // 关键：这一步以前会抛
      // 「同步 require 拿到未加载的模块：/shared/games/scoring.js」
      // —— 异常发生在 api.saveScore 之前，一局成绩都写不进去。
      // Node 侧测不出来（原生 require 直接读盘），只有浏览器加载链才暴露。
      assert.doesNotThrow(function () { page.onGameOver() })
      return new Promise(function (resolve) { setTimeout(resolve, 20) }).then(function () {
        assert.strictEqual(posted.length, 1, "应真的写出一条成绩")
        assert.strictEqual(posted[0].game, "snake")
        assert.strictEqual(posted[0].score, 40)
      })
    })
  })
})

/**
 * 从 browser.js 源码里读出 PRELOAD 数组。
 * @returns {Array<string>}
 */
function readPreload () {
  const src = fs.readFileSync(path.join(WEB, "games", "browser.js"), "utf8")
  const m = /const PRELOAD = \[([\s\S]*?)\]/.exec(src)
  assert.ok(m, "browser.js 里应能读出 PRELOAD")
  return (m[1].match(/"([^"]+)"/g) || []).map(function (s) { return s.slice(1, -1) })
}

/**
 * 解析模块请求路径（与 cjs-loader 同规则）。
 * @param {string} fromDir
 * @param {string} request
 * @returns {string}
 */
function resolvePath (fromDir, request) {
  if (request.charAt(0) === "/") return request
  const parts = (fromDir + "/" + request).split("/")
  const out = []
  for (let i = 0; i < parts.length; i++) {
    const p = parts[i]
    if (p === "" || p === ".") continue
    if (p === "..") { out.pop(); continue }
    out.push(p)
  }
  return "/" + out.join("/")
}

test("games：页面里 require 的模块都在 PRELOAD 里", function () {
  const preloaded = readPreload()
  // 扫 games 7 个页面源码里所有 require("...") 的请求串，换算成 URL 路径后核对
  GAMES_PAGES.forEach(function (name) {
    const file = "/games/pages/" + name + ".js"
    const src = fs.readFileSync(toDisk(file), "utf8")
    const dir = "/games/pages"
    const reqRe = /require\("([^"]+)"\)/g
    let m = reqRe.exec(src)
    while (m) {
      const target = resolvePath(dir, m[1])
      assert.ok(
        preloaded.indexOf(target) >= 0,
        name + " require 了 " + target + "，但 browser.js 的 PRELOAD 里没有 —— 浏览器里会加载失败"
      )
      m = reqRe.exec(src)
    }
  })
})

test("games：PRELOAD 里有 scoring.js（4 个游戏结算都要它）", function () {
  const preloaded = readPreload()
  assert.ok(
    preloaded.indexOf("/shared/games/scoring.js") >= 0,
    "PRELOAD 必须含 /shared/games/scoring.js —— 4 个页面的 saveResult() 同步 require 它"
  )
})
