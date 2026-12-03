"use strict"
/**
 * study-loading-order.test.js —— 浏览器加载顺序回归（Task 15 审查 Critical）
 *
 * index.html 的真实顺序是：ui/app/llm/charts → 页面脚本（:27-36）→ 功能类脚本（:38-55）。
 * 页面若在 IIFE 顶部取 `window.StudyHubFeatures.<name>`，那一刻全局还不存在，
 * `feature` 会固化 null，之后的 `if (feature && ...)` 永远为假 —— 浏览器路径整条失效。
 *
 * 本套件按 index.html 的真实顺序用 vm.runInThisContext 逐个加载同一份源码，
 * 再断言 5 个在册页（session/unit/library/settings/supply）的 render 确实调到了
 * `window.StudyHubFeatures.<name>.mount`。把 currentFeature 改回顶部 const 时本套件必红。
 *
 * 另有一条用例守住 Node 旧分支：没有全局功能类时，页面仍走旧 render。
 */

const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")

const ROOT = path.resolve(__dirname, "..", "..")
const WEB = path.join(ROOT, "client", "study")
const FEATURES = path.join(ROOT, "shared", "features", "study")

/** 5 个在册页（页面脚本名 = 功能类名） */
const PAGES = ["session", "unit", "library", "settings", "supply"]

/* ------------------------------------------------------------------ *
 * 一、Node 旧分支：没有 window.StudyHubFeatures 时仍走旧 render
 * ------------------------------------------------------------------ */

test("Node 旧分支：没有全局功能类时，session 页仍走旧 render", async function () {
  const dom = require("../web/dom-stub.js")
  dom.install()
  global.window = global
  // app.js 会在 document 上挂 DOMContentLoaded（web/dom-stub 没实现）
  global.document.addEventListener = function () {}

  // 前置：Node 下没有功能类全局（浏览器里才有）
  assert.equal(global.window.StudyHubFeatures, undefined)

  require("../../client/study/app.js")
  const sessionPage = require("../../client/study/pages/session.js")

  const seen = []
  global.fetch = async function (url) {
    seen.push(String(url))
    if (String(url).indexOf("/study/api/session") === 0) {
      return {
        ok: true,
        status: 200,
        json: async function () {
          return {
            session: { id: "s1", total: 1, tracks: "algorithm" },
            queue: [{ unit_id: "u1", seq: 1, state: "current", title: "第一题", track: "algorithm" }],
          }
        },
      }
    }
    return { ok: true, status: 200, json: async function () { return { session: {}, tracks: [] } } }
  }

  const view = global.document.createElement("div")
  await sessionPage.render(view)

  assert.ok(seen.indexOf("/study/api/session") !== -1, "旧 render 要打 GET /study/api/session")
  assert.ok(view.textContent.indexOf("本次学习") !== -1, "旧 render 要画出页头")
  assert.ok(view.textContent.indexOf("第一题") !== -1, "旧 render 要画出队列项")
})

/* ------------------------------------------------------------------ *
 * 二、浏览器真实加载顺序：页面脚本 → 功能类脚本
 * ------------------------------------------------------------------ */

/**
 * 读 index.html，按顺序取出 `/study/*.js`。
 * @returns {string[]} 相对 client/study 的路径，如 "pages/session.js"
 */
function readScripts () {
  const html = fs.readFileSync(path.join(WEB, "index.html"), "utf8")
  const out = []
  const re = /<script\s+src="\/study\/([^"]+)"><\/script>/g
  let m
  while ((m = re.exec(html)) !== null) out.push(m[1])
  return out
}

/** 页面脚本在 client/study 下；features/ 由服务端映射到 shared/features/study（server/study/app.js:101） */
function resolveScript (rel) {
  return rel.indexOf("features/") === 0
    ? path.join(FEATURES, rel.slice("features/".length))
    : path.join(WEB, rel)
}

/** 铺一个够页面脚本加载与「只调 mount」的极简 DOM */
function installDom (dom) {
  dom.install()
  global.window = globalThis
  const byId = {}
  global.document.addEventListener = function () {}
  global.document.getElementById = function (id) { return byId[id] || null }
  global.document._register = function (node, id) { byId[id] = node; return node }
  const view = global.document.createElement("main")
  view.setAttribute("id", "view")
  const tabs = global.document.createElement("nav")
  tabs.setAttribute("id", "tabs")
}

/**
 * 按 index.html 顺序加载，返回被加载的脚本清单。
 * @returns {string[]}
 */
function loadInIndexOrder () {
  const dom = require("../web/dom-stub.js")
  installDom(dom)
  const scripts = readScripts()
  scripts.forEach(function (rel) {
    const abs = resolveScript(rel)
    vm.runInThisContext(fs.readFileSync(abs, "utf8"), { filename: abs })
  })
  return scripts
}

test("按 index.html 顺序加载后，5 个在册页的 render 都调到真实 feature.mount", async function () {
  const scripts = loadInIndexOrder()

  // 前提校验：加载顺序确实是「页面脚本在前、功能类脚本在后」
  const pageAt = {}
  const featureAt = {}
  scripts.forEach(function (rel, i) {
    const m = /^pages\/([^/]+)\.js$/.exec(rel)
    if (m) pageAt[m[1]] = i
    const f = /^features\/([^/]+)\/browser\.js$/.exec(rel)
    if (f) featureAt[f[1]] = i
  })
  PAGES.forEach(function (name) {
    assert.ok(pageAt[name] !== undefined, "index.html 要引 pages/" + name + ".js")
    assert.ok(featureAt[name] !== undefined, "index.html 要引 features/" + name + "/browser.js")
    assert.ok(pageAt[name] < featureAt[name], "页面脚本必须先于功能类脚本（这正是 bug 的前提）")
  })

  const A = global.StudyHub
  assert.ok(A && A.pages, "页面要注册到 window.StudyHub.pages")

  // 功能类全局链路：core.js 挂 .Core、browser.js 挂 .Browser 与 .mount
  // 这一段同时覆盖「浏览器全局分支零覆盖」——页面不传 Core，browser 必须自己从全局取到。
  PAGES.forEach(function (name) {
    const slot = global.StudyHubFeatures && global.StudyHubFeatures[name]
    assert.ok(slot, "功能类脚本要挂 window.StudyHubFeatures." + name)
    assert.equal(typeof slot.Core, "object", name + " 要有全局 Core")
    assert.equal(typeof slot.Browser, "object", name + " 要有全局 Browser")
    assert.equal(typeof slot.mount, "function", name + " 要有全局 mount")
  })

  // 用可观测 spy 包住**真实** mount：记录调用，再原样转到真实实现，
  // 于是「全局 Core 解析 + 真实渲染」都被覆盖，而不只是计数。
  const calls = {}
  const optsSeen = {}
  const handles = {}
  PAGES.forEach(function (name) {
    const slot = global.StudyHubFeatures[name]
    const realMount = slot.mount
    calls[name] = 0
    slot.mount = function (container, opts) {
      calls[name] += 1
      optsSeen[name] = opts || {}
      const handle = realMount(container, opts)
      handles[name] = handle
      return handle
    }
  })

  // 真实 mount 会触发 core 的 load → api.getJson → fetch，统一给空响应
  global.fetch = async function () {
    return { ok: true, status: 200, json: async function () { return {} } }
  }

  const params = { session: {}, unit: { id: "db:mvcc" }, library: {}, settings: {}, supply: {} }
  for (const name of PAGES) {
    const page = A.pages[name]
    assert.ok(page && typeof page.render === "function", "页面要注册 render：" + name)
    const holder = global.document.createElement("div")
    await page.render(holder, params[name])
    assert.equal(calls[name], 1, name + " 页的 render 必须调到 feature.mount（浏览器路径失效了）")
    assert.equal(optsSeen[name].api, A, name + " 页要把 api 注入功能类")
    assert.ok(optsSeen[name].ui, name + " 页要把 ui 注入功能类")
    // 真 mount 的返回值必须带 load（页面靠它拉数据），且容器里已有渲染产物
    assert.equal(typeof (handles[name] && handles[name].load), "function", name + " 的 mount 要返回 handle.load")
    assert.equal(holder.children.length, 1, name + " 页要把功能类容器挂进 holder")
    assert.ok(holder.children[0].children.length > 0, name + " 功能类要在容器里画出内容（全局 Core 链路要通）")
  }
})
