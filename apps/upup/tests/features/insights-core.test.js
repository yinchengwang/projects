"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/insights").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 置顶优先→未归档优先→创建时间倒序，并给出计数", function () {
  const core = makeCore([
    { id: "i1", content: "归档", tags: [], pinned: false, archived: true, createdAt: "2026-01-01T00:00:00.000Z" },
    { id: "i2", content: "普通", tags: ["a"], pinned: false, archived: false, createdAt: "2026-01-02T00:00:00.000Z" },
    { id: "i3", content: "置顶", tags: [], pinned: true, archived: false, createdAt: "2026-01-03T00:00:00.000Z" }
  ])
  const vm = core.view()
  assert.deepEqual(vm.items.map(function (i) { return i.content }), ["置顶", "普通", "归档"])
  assert.equal(vm.items[0].pinned, true)
  assert.equal(vm.items[1].tags[0], "a")
  assert.equal(vm.count, 3)
  assert.equal(vm.pinnedCount, 1)
})

test("add() 快速记录一条闪念后视图同步", function () {
  const core = makeCore([])
  const vm = core.add({ content: "  一个想法  ", tags: ["x"] })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].content, "一个想法")
  assert.equal(core.find(vm.items[0].id).pinned, false)
  assert.equal(core.find(vm.items[0].id).archived, false)
})

test("空内容不写入", function () {
  const core = makeCore([])
  assert.equal(core.add({ content: "   " }).count, 0)
})

test("togglePin(id) 置顶开关后视图同步", function () {
  const core = makeCore([{ id: "i1", content: "x", tags: [], pinned: false, archived: false }])
  assert.equal(core.togglePin("i1").items[0].pinned, true)
  assert.equal(core.togglePin("i1").items[0].pinned, false)
})

test("remove() 后视图同步，view() 每次返回全新对象", function () {
  const core = makeCore([
    { id: "i1", content: "a", tags: [], pinned: false, archived: false, createdAt: "2026-01-01T00:00:00.000Z" },
    { id: "i2", content: "b", tags: [], pinned: false, archived: false, createdAt: "2026-01-02T00:00:00.000Z" }
  ])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  assert.equal(core.remove("i1").count, 1)
  assert.equal(core.find("i1"), null)
})
