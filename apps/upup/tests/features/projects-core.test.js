"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/projects").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 按进行中→开发中→已归档排序，并给出状态/技术栈/亮点", function () {
  const core = makeCore([
    { id: "p1", name: "归档", status: "archived", stars: 1, createdAt: "2026-01-01T00:00:00.000Z" },
    { id: "p2", name: "开发中", status: "wip", stars: 3, createdAt: "2026-01-02T00:00:00.000Z" },
    { id: "p3", name: "进行中", status: "active", stars: 5, techStack: ["a", "b", "c", "d", "e"], highlights: ["1", "2", "3"], createdAt: "2026-01-03T00:00:00.000Z" }
  ])
  const vm = core.view()
  assert.deepEqual(vm.items.map(function (i) { return i.name }), ["进行中", "开发中", "归档"])
  assert.equal(vm.items[0].statusLabel, "进行中")
  assert.equal(vm.items[0].techStack.length, 4, "技术栈最多 4 个")
  assert.equal(vm.items[0].highlights.length, 2, "亮点最多 2 条")
  assert.equal(vm.activeCount, 1)
  assert.equal(vm.count, 3)
})

test("progress(id, n) 的百分比边界：0 / 100 / 超过 100 夹取", function () {
  const core = makeCore([{ id: "p1", name: "项目", status: "active", progress: 0 }])
  assert.equal(core.progress("p1", 0).items[0].percent, 0)
  assert.equal(core.find("p1").progress, 0)
  assert.equal(core.progress("p1", 50).items[0].percent, 50)
  assert.equal(core.progress("p1", 100).items[0].percent, 100)
  const over = core.progress("p1", 150)
  assert.equal(over.items[0].percent, 100, "超过 100 夹取到 100")
  assert.equal(core.find("p1").progress, 100)
  assert.equal(core.progress("p1", -20).items[0].percent, 0, "负数夹取到 0")
})

test("update({progress:150}) 夹到 100，负数夹到 0", function () {
  const core = makeCore([{ id: "p1", name: "项目", progress: 10, status: "active" }])
  core.update("p1", { progress: 150 })
  assert.equal(core.find("p1").progress, 100)
  core.update("p1", { progress: -20 })
  assert.equal(core.find("p1").progress, 0)
})

test("add() 按逗号/顿号/换行拆分后追加，update()/remove() 视图同步", function () {
  const core = makeCore([])
  const vm = core.add({ name: "新项目", desc: "D", stack: "TypeScript, Vue、Node", formHighlights: "离线优先\n零依赖", status: "wip" })
  assert.equal(vm.items.length, 1)
  assert.deepEqual(core.find(vm.items[0].id).techStack, ["TypeScript", "Vue", "Node"])
  assert.deepEqual(core.find(vm.items[0].id).highlights, ["离线优先", "零依赖"])
  assert.equal(core.update(vm.items[0].id, { name: "改名" }).items[0].name, "改名")
  assert.equal(core.remove(vm.items[0].id).count, 0)
})

test("空项目名不写入", function () {
  const core = makeCore([])
  assert.equal(core.add({ name: "  ", stack: "x" }).count, 0)
})

test("view() 每次返回全新对象", function () {
  const core = makeCore([{ id: "p1", name: "P", status: "active", stars: 3, createdAt: "2026-01-01T00:00:00.000Z" }])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
})
