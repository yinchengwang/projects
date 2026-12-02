"use strict"
/* kh-interview-bank-browser.test.js —— 面试题库浏览器层：list/detail 与收藏 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")
const seedData = require("../../shared/knowledge/seed-data.js")

function makeStore () {
  const store = fakes.createFakeObjectStore({ viewed: [], bookmarks: [] })
  store.markViewed = function (id) {
    const s = store.get()
    if (s.viewed.indexOf(id) < 0) store.update({ viewed: s.viewed.concat([id]) })
    return store.get()
  }
  store.toggleBookmark = function (id) {
    const s = store.get()
    const list = s.bookmarks.slice()
    const i = list.indexOf(id)
    if (i >= 0) list.splice(i, 1)
    else list.push(id)
    store.update({ bookmarks: list })
    return store.get()
  }
  return store
}

function mountWith (opts) {
  const store = makeStore()
  const bridge = harness.loadBrowser("shared/features/knowledge/interview-bank")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store, seedData: seedData }, opts || {}))
  return { handle: handle, container: container, store: store }
}

function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

function findByText (node, text) {
  function walk (n) {
    if (n._text === text) return n
    for (const c of (n.children || [])) {
      const f = walk(c)
      if (f) return f
    }
    return null
  }
  return walk(node)
}

test("mount 渲染 kh-page/kh-tabs/kh-chip/kh-list-row/kh-input", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.ok(collectByClass(r.container, "kh-tab").length >= 2)
  assert.ok(collectByClass(r.container, "kh-chip").length >= 4)
  assert.equal(collectByClass(r.container, "kh-row-btn").length, seedData.INTERVIEW_BANK.algorithm.length)
  assert.equal(collectByClass(r.container, "kh-input").length, 1)
})

test("打开题目记已读、收藏写入 store，DOM 与 onChanged 同步", function () {
  let changed = 0
  const r = mountWith({ onChanged: function () { changed++ } })
  collectByClass(r.container, "kh-row-btn")[0].fire("click", { currentTarget: { dataset: { id: "ib-a-1" } } })
  assert.ok(r.store.get().viewed.indexOf("ib-a-1") >= 0)
  findByText(r.container, "收藏").fire("click", { currentTarget: { dataset: { id: "ib-a-1" } } })
  assert.ok(r.store.get().bookmarks.indexOf("ib-a-1") >= 0)
  assert.ok(changed >= 1)
})

test("只看收藏筛选生效；unmount 后 refresh 不再重绘", function () {
  const r = mountWith()
  collectByClass(r.container, "kh-row-btn")[0].fire("click", { currentTarget: { dataset: { id: "ib-a-1" } } })
  findByText(r.container, "收藏").fire("click", {})
  findByText(r.container, "关闭").fire("click", {})
  const toggle = collectByClass(r.container, "kh-btn").filter(function (n) {
    return String(n._text).indexOf("只看收藏") >= 0
  })[0]
  toggle.fire("click", {})
  assert.equal(collectByClass(r.container, "kh-row-btn").length, 1)
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
