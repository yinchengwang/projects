"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/reading").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 按在读→想读→搁置→已读排序，并给出进度百分比", function () {
  const core = makeCore([
    { id: "r1", title: "已读", totalPages: 100, currentPage: 100, status: "finished", createdAt: "2026-01-01T00:00:00.000Z" },
    { id: "r2", title: "想读", totalPages: 0, currentPage: 0, status: "wishlist", createdAt: "2026-01-02T00:00:00.000Z" },
    { id: "r3", title: "在读", totalPages: 200, currentPage: 50, status: "reading", createdAt: "2026-01-03T00:00:00.000Z" }
  ])
  const vm = core.view()
  assert.deepEqual(vm.items.map(function (i) { return i.title }), ["在读", "想读", "已读"])
  assert.equal(vm.items[0].percent, 25)
  assert.equal(vm.items[0].progressText, "50 / 200 页")
  assert.equal(vm.items[1].percent, 0, "未设总页数时进度为 0")
  assert.equal(vm.items[1].progressText, "未设总页数")
  assert.equal(vm.items[2].percent, 100)
  assert.equal(vm.count, 3)
  assert.equal(vm.readingCount, 1)
  assert.equal(vm.finishedCount, 1)
})

test("add() 夹取页码；读满自动转已读并记完成时间", function () {
  const core = makeCore([])
  const vm = core.add({ title: "新书", totalPages: 100, currentPage: 999, status: "reading" })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].current, 100)
  assert.equal(vm.items[0].percent, 100)
  assert.equal(vm.items[0].status, "finished")
  assert.equal(typeof core.find(vm.items[0].id).finishedAt, "string")
})

test("progress(id, n) 的 0 / 100 / 超上限边界都在 core 里计算", function () {
  const core = makeCore([
    { id: "r1", title: "书", totalPages: 200, currentPage: 0, status: "wishlist" }
  ])
  assert.equal(core.progress("r1", 0).items[0].percent, 0)
  assert.equal(core.find("r1").status, "wishlist", "0 页不触发想读→在读")
  assert.equal(core.progress("r1", 50).items[0].percent, 25)
  assert.equal(core.find("r1").status, "reading", "从第 1 页开始转为在读")
  assert.equal(core.progress("r1", 200).items[0].percent, 100)
  assert.equal(core.find("r1").status, "finished")
  const over = core.progress("r1", 999)
  assert.equal(over.items[0].current, 200, "超过总页数夹取到总页数")
  assert.equal(over.items[0].percent, 100, "百分比夹取到 100")
})

test("update()/remove() 后视图同步，view() 每次返回全新对象", function () {
  const core = makeCore([
    { id: "r1", title: "旧", totalPages: 100, currentPage: 10, status: "reading", createdAt: "2026-01-01T00:00:00.000Z" },
    { id: "r2", title: "二", totalPages: 100, currentPage: 0, status: "paused", createdAt: "2026-01-02T00:00:00.000Z" }
  ])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  assert.equal(core.update("r1", { title: "新" }).items.filter(function (i) { return i.id === "r1" })[0].title, "新")
  assert.equal(core.remove("r2").count, 1)
})

test("总页数为 0 时 progress 不自动完成，负数页码夹取到 0", function () {
  const core = makeCore([{ id: "r1", title: "书", totalPages: 0, currentPage: 0, status: "reading" }])
  const vm = core.progress("r1", -5)
  assert.equal(vm.items[0].current, 0)
  assert.equal(vm.items[0].percent, 0)
  assert.equal(vm.items[0].status, "reading")
})
