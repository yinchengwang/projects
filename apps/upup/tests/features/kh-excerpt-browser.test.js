"use strict"
/* kh-excerpt-browser.test.js —— 摘录浏览器层：源页面 class 与收藏/状态/删除双变 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const ITEMS = [
  { id: "e1", content: "闭包是函数与环境的组合", book: "JS 权威指南", tags: ["js"], status: "reading", favorite: false, note: "", createdAt: "2026-01-01T00:00:00.000Z" },
  { id: "e2", content: "B+ 树适合范围查询", book: "数据库系统概念", tags: ["db"], status: "mastered", favorite: true, note: "重点", createdAt: "2026-01-02T00:00:00.000Z" }
]

function makeStore (items) {
  const store = fakes.createFakeListStore(items)
  store.addExcerpt = function (input) {
    return store.add(Object.assign({ content: "", book: "", tags: [], note: "", favorite: false, status: "reading" }, input))
  }
  store.toggleFavorite = function (id) {
    const it = store.find(id)
    if (!it) return null
    return store.update(id, { favorite: !it.favorite })
  }
  store.setStatus = function (id, status) { return store.update(id, { status: status }) }
  store.derive = function () {
    const list = store.getAll()
    const books = {}, tags = {}
    list.forEach(function (e) {
      if (e.book) books[e.book] = true
      ;(e.tags || []).forEach(function (t) { tags[t] = true })
    })
    const stats = { total: list.length, favorites: 0, reading: 0, mastered: 0, books: Object.keys(books).length }
    list.forEach(function (e) {
      if (e.favorite) stats.favorites += 1
      if (e.status === "reading") stats.reading += 1
      if (e.status === "mastered") stats.mastered += 1
    })
    return { books: Object.keys(books), tags: Object.keys(tags), stats: stats }
  }
  return store
}

function mountWith (items, opts) {
  const store = makeStore(items)
  const bridge = harness.loadBrowser("shared/features/knowledge/excerpt")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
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
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

test("mount 渲染源页面结构：kh-page/kh-chip/kh-list-row/kh-input 与统计", function () {
  const r = mountWith(ITEMS)
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.equal(collectByClass(r.container, "kh-list-row").length, 2)
  assert.ok(collectByClass(r.container, "kh-chip").length >= 2)
  assert.equal(collectByClass(r.container, "kh-input").length, 1)
  assert.equal(collectByClass(r.container, "stat-grid").length, 1)
})

test("打开详情后收藏与切换状态：store 变化、DOM 重绘、onChanged 触发", function () {
  let changed = 0
  const r = mountWith(ITEMS, { onChanged: function () { changed++ } })
  const rows = collectByClass(r.container, "kh-row-btn")
  rows[0].fire("click", { currentTarget: { dataset: { id: "e1" } } })
  assert.ok(collectByClass(r.container, "kh-quiz-stem").length >= 1)
  findByText(r.container, "收藏").fire("click", {})
  assert.equal(r.store.find("e1").favorite, true)
  findByText(r.container, "切换状态（当前：在读）").fire("click", {})
  assert.equal(r.store.find("e1").status, "read")
  assert.ok(changed >= 2)
})

test("删除按钮确认后 store 删除且 DOM 重绘；unmount 后 refresh 无效", function () {
  const platform = require("../../shared/platform.js")
  const r = mountWith(ITEMS)
  collectByClass(r.container, "kh-row-btn")[0].fire("click", { currentTarget: { dataset: { id: "e1" } } })
  findByText(r.container, "删除").fire("click", {})
  platform.__testClickModal(true)
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("e1"), null)
    assert.equal(collectByClass(r.container, "kh-list-row").length, 1)
    r.handle.unmount()
    assert.equal(r.container.children.length, 0)
    r.handle.refresh()
    assert.equal(r.container.children.length, 0)
  })
})
