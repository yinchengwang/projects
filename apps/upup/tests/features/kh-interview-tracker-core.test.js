"use strict"
/* kh-interview-tracker-core.test.js —— 面试追踪逻辑核：interviews 列表域 + 状态机 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const COMPANIES = [
  { id: "c1", name: "字节", position: "后端", status: "投递", salary: "30k", notes: "内推", timeline: [], createdAt: "2026-01-01T00:00:00.000Z" },
  { id: "c2", name: "腾讯", position: "C++", status: "offer", salary: "35k", notes: "", timeline: [{ id: "r1", type: "一面", content: "问了 TCP", date: "2026-01-10" }], createdAt: "2026-01-05T00:00:00.000Z" }
]

function makeStore () {
  const store = fakes.createFakeListStore(COMPANIES)
  store.addCompany = function (input) {
    return store.add(Object.assign({ name: "", position: "", status: "投递", salary: "", notes: "", timeline: [] }, input))
  }
  store.updateStatus = function (id, status) { return store.update(id, { status: status }) }
  store.addInterviewRecord = function (id, record) {
    const c = store.find(id)
    if (!c) return null
    return store.update(id, { timeline: (c.timeline || []).concat([record]) })
  }
  return store
}

function makeCore (store) {
  return harness.loadCore("shared/features/knowledge/interview-tracker").create({ store: store || makeStore() })
}

test("view() 返回公司列表、状态色与进度，时间线条数来自真实字段", function () {
  const vm = makeCore().view()
  assert.equal(vm.list.length, 2)
  assert.equal(vm.list[0].status, "投递")
  assert.equal(vm.list[0].progress, 0)
  assert.equal(vm.list[0].statusColor, "#64748B")
  assert.equal(vm.list[1].status, "offer")
  assert.equal(vm.list[1].timelineCount, 1)
  assert.equal(vm.stats.total, 2)
  assert.equal(vm.stats.active, 1)
})

test("投递状态机推进写回 store，详情时间线倒序且类型标签正确", function () {
  const store = makeStore()
  const core = makeCore(store)
  core.open("c1")
  core.changeStatus("一面")
  assert.equal(store.find("c1").status, "一面")
  core.addRecord("一面", "问了智能指针")
  const vm = core.view()
  assert.equal(vm.current.status, "一面")
  assert.equal(vm.current.timeline.length, 1)
  assert.equal(vm.current.timeline[0].typeLabel, "一面")
  assert.equal(vm.current.timeline[0].content, "问了智能指针")
})

test("新增公司与删除写回 store；view() 每次新对象", function () {
  const store = makeStore()
  const core = makeCore(store)
  core.setForm("name", "阿里")
  core.setForm("position", "后端")
  core.saveCompany()
  assert.equal(store.count(), 3)
  const added = core.view().list.filter(function (c) { return c.name === "阿里" })[0]
  assert.equal(added.status, "投递")
  core.remove(added.id)
  assert.equal(store.count(), 2)
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.list, b.list)
  assert.notEqual(a.list[0], b.list[0])
})
