"use strict"
/* kh-excerpt-core.test.js —— 摘录逻辑核：list store 自定义方法 + 真实 EXCERPT_STATUS */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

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

function makeCore (items) {
  return harness.loadCore("shared/features/knowledge/excerpt").create({ store: makeStore(items) })
}

const ITEMS = [
  { id: "e1", content: "闭包是函数与环境的组合", book: "JS 权威指南", tags: ["js", "前端"], status: "reading", favorite: false, note: "", createdAt: "2026-01-01T00:00:00.000Z" },
  { id: "e2", content: "B+ 树适合范围查询", book: "数据库系统概念", tags: ["db"], status: "mastered", favorite: true, note: "重点", createdAt: "2026-01-02T00:00:00.000Z" }
]

test("view() 返回摘录列表/书籍/标签/统计，状态标签来自 EXCERPT_STATUS", function () {
  const vm = makeCore(ITEMS).view()
  assert.equal(vm.items.length, 2)
  assert.equal(vm.items[0].statusLabel, "在读")
  assert.equal(vm.items[1].statusLabel, "精读")
  assert.equal(vm.stats.total, 2)
  assert.equal(vm.stats.favorites, 1)
  assert.equal(vm.books.length, 2)
  assert.ok(vm.tags.indexOf("js") >= 0)
})

test("search/filter 按内容与书籍筛选，vm 每次返回新对象", function () {
  const core = makeCore(ITEMS)
  core.search("B+")
  core.filterBook("数据库系统概念")
  const vm = core.view()
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].id, "e2")
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
})

test("toggleFavorite/cycleStatus 写回 store 并同步视图", function () {
  const store = makeStore(ITEMS)
  const core = harness.loadCore("shared/features/knowledge/excerpt").create({ store: store })
  core.toggleFavorite("e1")
  assert.equal(store.find("e1").favorite, true)
  core.cycleStatus("e1")
  assert.equal(store.find("e1").status, "read")
  const vm = core.view()
  assert.equal(vm.items[0].statusLabel, "读过")
})

test("add/remove 增删摘录", function () {
  const core = makeCore([])
  let vm = core.add({ content: "新摘抄", book: "书", tags: ["a"], note: "笔记" })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].status, "reading")
  vm = core.remove(vm.items[0].id)
  assert.equal(vm.items.length, 0)
})
