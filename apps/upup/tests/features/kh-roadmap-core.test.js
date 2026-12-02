"use strict"
/* kh-roadmap-core.test.js —— 项目路线逻辑核：studyProjects 列表域 + PROJECT_* 常量 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const PROJECTS = [
  { id: "p1", name: "手写 STL", description: "容器实现", status: "进行中", priority: "高", tags: ["cpp"], knowledgeLinks: ["n1"], createdAt: "2026-01-01T00:00:00.000Z" },
  { id: "p2", name: "Mini-Raft", description: "一致性", status: "已完成", priority: "中", tags: ["go"], knowledgeLinks: [], createdAt: "2026-02-01T00:00:00.000Z" }
]

function makeStore (items) {
  const store = fakes.createFakeListStore(items)
  store.addProject = function (input) {
    return store.add(Object.assign({ name: "", description: "", status: "规划中", priority: "中", tags: [], knowledgeLinks: [] }, input))
  }
  store.updateProject = function (id, patch) {
    return store.update(id, Object.assign({}, patch, { updatedAt: "2026-03-01T00:00:00.000Z" }))
  }
  return store
}

function makeCore () {
  const store = makeStore(PROJECTS)
  return harness.loadCore("shared/features/knowledge/roadmap").create({
    store: store, knowledgeStore: fakes.createFakeListStore([{ id: "n1", name: "指针" }])
  })
}

test("view() 返回项目列表与统计，状态/优先级标签来自 PROJECT_* 常量", function () {
  const vm = makeCore().view()
  assert.equal(vm.list.length, 2)
  assert.equal(vm.list[0].statusLabel, "进行中")
  assert.equal(vm.list[0].priorityLabel, "高")
  assert.equal(vm.stats.total, 2)
  assert.equal(vm.stats.doing, 1)
  assert.equal(vm.stats.done, 1)
})

test("详情把 knowledgeLinks 映射成节点名；filter 按状态筛选", function () {
  const core = makeCore()
  core.open("p1")
  const vm = core.view()
  assert.equal(vm.current.knowledgeLinks[0].name, "指针")
  core.filter("已完成")
  assert.equal(core.view().list.length, 1)
  assert.equal(core.view().list[0].id, "p2")
})

test("状态流转、增删写回 store，view() 每次返回新对象", function () {
  const store = makeStore(PROJECTS)
  const core = harness.loadCore("shared/features/knowledge/roadmap").create({
    store: store, knowledgeStore: fakes.createFakeListStore([])
  })
  core.open("p1")
  core.changeStatus("已完成")
  assert.equal(store.find("p1").status, "已完成")
  core.setForm("name", "新项目")
  core.setForm("description", "描述")
  core.setForm("tags", "a")
  core.add()
  assert.equal(store.count(), 3)
  const vm = core.view()
  core.remove(store.find("p1").id)
  assert.equal(core.view().list.length, 2)
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.list, b.list)
  assert.notEqual(a.list[0], b.list[0])
  assert.equal(vm.stats.done, 2)
})
