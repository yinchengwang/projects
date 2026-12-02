"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/resources").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 返回标题/链接/类型/星级，未归档优先且按星级排序", function () {
  const core = makeCore([
    { id: "r1", title: "一星", url: "https://a", type: "article", category: "other", stars: 1, archived: false },
    { id: "r2", title: "五星", url: "https://b", type: "book", category: "backend", stars: 5, archived: false, note: "必读" },
    { id: "r3", title: "归档五星", url: "https://c", type: "doc", category: "other", stars: 5, archived: true }
  ])
  const vm = core.view()
  assert.equal(vm.items.length, 3)
  assert.equal(vm.items[0].title, "五星")
  assert.equal(vm.items[0].url, "https://b")
  assert.equal(vm.items[0].typeLabel, "书籍")
  assert.equal(vm.items[0].excerpt, "必读")
  assert.equal(vm.items[2].title, "归档五星", "归档排最后")
  assert.equal(vm.count, 3)
  assert.equal(vm.archivedCount, 1)
})

test("add() 追加后 view() 里出现新资源", function () {
  const core = makeCore([])
  const vm = core.add({ title: "新资源", url: "https://x", type: "video", category: "ai", stars: 4 })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].title, "新资源")
  assert.equal(vm.items[0].typeLabel, "视频")
  assert.equal(vm.items[0].stars, 4)
})

test("open(id) 返回待打开 url，不改 store（实际打开在 browser 层）", function () {
  const core = makeCore([
    { id: "r1", title: "a", url: "https://example.com", type: "article", stars: 3 },
    { id: "r2", title: "b", type: "book", stars: 3 }
  ])
  const result = core.open("r1")
  assert.equal(result.url, "https://example.com")
  assert.equal(result.id, "r1")
  assert.equal(core.open("r2").url, "")
  assert.equal(core.open("missing").url, "")
  assert.equal(core.view().count, 2)
})

test("remove() 删除后视图同步，view() 每次返回全新对象", function () {
  const core = makeCore([
    { id: "r1", title: "a", url: "https://a", type: "article", stars: 3 },
    { id: "r2", title: "b", url: "https://b", type: "book", stars: 4 }
  ])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  assert.equal(core.remove("r1").count, 1)
  assert.equal(core.archive("r2").items.filter(function (i) { return i.id === "r2" })[0].archived, true)
})
