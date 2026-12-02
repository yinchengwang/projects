"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items, opts) {
  const store = fakes.createFakeListStore(items)
  const core = harness.loadCore("shared/features/todo").create(
    Object.assign({ store: store }, opts || {}))
  return { core: core, store: store }
}

test("view() 只显示 visible 条未完成项并给出去重后的标题", function () {
  const r = makeCore([
    { id: "t1", title: "写代码", done: false, priority: "med" },
    { id: "t2", title: "读文档", done: false, priority: "high" },
    { id: "t3", title: "已完成", done: true, priority: "low" }
  ], { visible: 1 })
  const vm = r.core.view()
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].title, "写代码")
  assert.equal(vm.title, "今日待办 · 2 项未完成")
  assert.equal(vm.openCount, 2)
})

test("toggle() 返回的新视图里该项 done 变 true", function () {
  const r = makeCore([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  assert.equal(r.core.view().items[0].done, false)
  const vm = r.core.toggle("t1")
  assert.equal(vm.items[0].done, true)
  assert.equal(vm.title, "今日待办 · 0 项未完成")
})

test("cyclePriority() 按 高→中→低→高 循环", function () {
  const r = makeCore([{ id: "t1", title: "写代码", done: false, priority: "high" }])
  assert.equal(r.core.cyclePriority("t1").items[0].priorityKey, "med")
  assert.equal(r.core.cyclePriority("t1").items[0].priorityKey, "low")
  assert.equal(r.core.cyclePriority("t1").items[0].priorityKey, "high")
})

test("add() 追加一条中等优先级待办", function () {
  const r = makeCore([])
  const vm = r.core.add("新任务")
  assert.equal(r.store.items.length, 1)
  assert.equal(vm.items[0].title, "新任务")
  assert.equal(vm.items[0].priorityKey, "med")
})

test("toggleAll() 切换后视图展示全部项", function () {
  const r = makeCore([
    { id: "t1", title: "a", done: false, priority: "med" },
    { id: "t2", title: "b", done: false, priority: "high" },
    { id: "t3", title: "c", done: false, priority: "low" }
  ], { visible: 1 })
  assert.equal(r.core.view().items.length, 1)
  assert.equal(r.core.toggleAll().items.length, 3)
  assert.equal(r.core.toggleAll().items.length, 1)
})
