"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/snippets").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 返回标题、摘要与语言/行数/收藏信息", function () {
  const core = makeCore([
    { id: "s1", title: "防抖", code: "function debounce() {}\nreturn 1", language: "typescript", description: "通用防抖", tags: ["util"], favorite: true, createdAt: new Date().toISOString() },
    { id: "s2", title: "异步上下文", code: "import asyncio", language: "python", tags: [], favorite: false }
  ])
  const vm = core.view()
  assert.equal(vm.items.length, 2)
  assert.equal(vm.items[0].title, "防抖")
  assert.equal(vm.items[0].languageLabel, "TypeScript")
  assert.equal(vm.items[0].lineCount, 2)
  assert.equal(vm.items[0].excerpt, "通用防抖")
  assert.equal(vm.items[0].favorite, true)
  assert.equal(vm.favoriteCount, 1)
  assert.equal(vm.count, 2)
})

test("add() 追加后 view() 里出现新条目", function () {
  const core = makeCore([])
  const vm = core.add({ title: "新片段", code: "const a = 1", language: "javascript" })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].title, "新片段")
  assert.equal(vm.items[0].languageLabel, "JavaScript")
})

test("copy(id) 返回待复制代码，不改 store", function () {
  const core = makeCore([{ id: "s1", title: "a", code: "copy me", language: "go" }])
  const result = core.copy("s1")
  assert.equal(result.code, "copy me")
  assert.equal(result.id, "s1")
  assert.equal(core.view().count, 1)
  assert.equal(core.copy("missing").code, "")
})

test("update()/remove() 后视图同步", function () {
  const core = makeCore([
    { id: "s1", title: "旧", code: "a", language: "go", favorite: false },
    { id: "s2", title: "b", code: "b", language: "go" }
  ])
  assert.equal(core.update("s1", { title: "新" }).items.filter(function (i) { return i.id === "s1" })[0].title, "新")
  assert.equal(core.toggle("s1").items.filter(function (i) { return i.id === "s1" })[0].favorite, true)
  assert.equal(core.remove("s2").count, 1)
})

test("view() 每次返回全新对象，收藏优先排序", function () {
  const core = makeCore([
    { id: "s1", title: "普通", code: "a", language: "go", favorite: false, createdAt: "2026-01-03T00:00:00.000Z" },
    { id: "s2", title: "收藏", code: "b", language: "go", favorite: true, createdAt: "2026-01-01T00:00:00.000Z" }
  ])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  assert.equal(a.items[0].title, "收藏")
})
