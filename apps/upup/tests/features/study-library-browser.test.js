"use strict"
/** study/library 功能类测试：browser 注入 ui/api，列表渲染与筛选 */
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const studyUI = require("../../client/study/ui.js")

const PAYLOAD = {
  total: 2,
  items: [
    { id: "db:mvcc", title: "MVCC", track: "database", kind: "card", status: "verified" },
    { id: "algo:lc-1", title: "两数之和", track: "algorithm", kind: "problem", status: "todo" },
  ],
}

function fakeApi (payload) {
  const calls = []
  return {
    calls: calls,
    getJson: function (path) { calls.push(path); return Promise.resolve(payload) },
  }
}

function collectText (node) {
  const out = []
  function walk (n) {
    if (n._text) out.push(String(n._text))
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out.join(" ")
}

function findByClass (node, cls) {
  function walk (n) {
    if (n.className && n.className.split(/\s+/).indexOf(cls) !== -1) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

function findById (node, id) {
  function walk (n) {
    if (n.attributes && n.attributes.id === id) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

function mountLibrary (payload, filter, extra) {
  const api = fakeApi(payload)
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/library")
  const handle = bridge.mount(container, Object.assign({
    api: api, ui: studyUI, filter: filter || {},
    Core: harness.loadCore("shared/features/study/library"),
  }, extra || {}))
  return { api: api, container: container, handle: handle }
}

test("load 后渲染单元行与筛选按钮，注入的 ui 生效", async function () {
  const r = mountLibrary(PAYLOAD, { track: "", q: "" })
  await r.handle.load()
  const text = collectText(r.container)
  assert.ok(text.indexOf("单元库") !== -1)
  assert.ok(text.indexOf("MVCC") !== -1)
  assert.ok(text.indexOf("两数之和") !== -1)
  assert.ok(findByClass(r.container, "unit-row"))
  assert.ok(findByClass(r.container, "stat-grid"))
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
})

test("点轨道筛选按钮走注入的 go 回调，不改 location", async function () {
  const hashes = []
  const r = mountLibrary(PAYLOAD, { track: "", q: "" }, {
    go: function (hash) { hashes.push(hash) },
  })
  await r.handle.load()
  const btn = findById(r.container, "library-track-algorithm")
  assert.ok(btn)
  btn.fire("click")
  assert.deepEqual(hashes, ["#/library?track=algorithm"])
})

test("搜索按钮用 setFilter + load 打到真实端点", async function () {
  const r = mountLibrary(PAYLOAD, { track: "database", q: "" })
  await r.handle.load()
  const search = findById(r.container, "library-q")
  assert.ok(search)
  search.value = "mvcc"
  const go = findById(r.container, "library-search")
  assert.ok(go)
  go.fire("click")
  await new Promise(function (resolve) { setTimeout(resolve, 0) })
  assert.equal(r.api.calls[1], "/study/api/units?track=database&q=mvcc")
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/library")
  const container = global.document.createElement("div")
  assert.throws(function () { bridge.mount(container, { ui: studyUI }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(container, { api: fakeApi({}) }) }, /需要注入 ui/)
})
