"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/notes").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 返回标题与摘要列表（逐字照做简报 notes 样例）", function () {
  const core = makeCore([
    { id: "n1", title: "JS 闭包", content: "闭包是函数与其词法环境的组合。", tags: ["js"] },
    { id: "n2", title: "CSS Grid", content: "二维布局。", tags: ["css"] }
  ])
  const vm = core.view()
  assert.equal(vm.items.length, 2)
  assert.equal(vm.items[0].title, "JS 闭包")
  assert.ok(vm.items[0].excerpt.length <= 120, "摘要应截断")
  assert.equal(vm.count, 2)
})

test("add() 追加后 view() 里出现新条目", function () {
  const core = makeCore([])
  const vm = core.add({ title: "新笔记", content: "内容" })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].title, "新笔记")
})

test("remove() 删除后视图同步", function () {
  const core = makeCore([{ id: "n1", title: "a", content: "b", tags: [] }])
  const vm = core.remove("n1")
  assert.equal(vm.items.length, 0)
})

test("find(id) 取详情，update(id) 局部更新后视图同步", function () {
  const core = makeCore([{ id: "n1", title: "旧标题", content: "b", tags: ["x"], category: "frontend" }])
  assert.equal(core.find("n1").title, "旧标题")
  const vm = core.update("n1", { title: "新标题" })
  assert.equal(vm.items[0].title, "新标题")
  assert.equal(core.find("n1").content, "b")
})

test("view() 每次返回全新对象，置顶优先且摘要截断为 60 字", function () {
  const core = makeCore([
    { id: "n1", title: "普通", content: "x".repeat(100), tags: [], pinned: false, updatedAt: "2026-01-01T00:00:00.000Z" },
    { id: "n2", title: "置顶", content: "短内容", tags: ["a", "b", "c", "d"], pinned: true, updatedAt: "2026-01-02T00:00:00.000Z" }
  ])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  assert.equal(a.items[0].title, "置顶")
  assert.ok(a.items[1].excerpt.length <= 61, "超长摘要截断到 60 字并带省略号")
  assert.equal(a.items[1].excerpt.slice(-1), "…")
  assert.equal(a.items[0].tags.length, 3, "标签最多显示 3 个")
  assert.equal(a.pinnedCount, 1)
})
