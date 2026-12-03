"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

/**
 * 按真实 store（shared/trip/store.js）的方法形状造内存替身：
 * listSync / list / get / add / update / remove / getPhotoUrls
 */
function fakeTripStore (rows) {
  const data = (rows || []).slice()
  const store = {
    calls: [],
    listSync: function () { return data.slice() },
    list: function () { return Promise.resolve(this.listSync()) },
    get: function (id) {
      return Promise.resolve(data.filter(function (r) { return r.id === id })[0] || null)
    },
    add: function (input) {
      const rec = Object.assign({ id: "t" + (data.length + 1) }, input || {})
      data.push(rec)
      return Promise.resolve(rec)
    },
    update: function (id, patch) {
      const found = data.filter(function (r) { return r.id === id })[0]
      if (found) Object.assign(found, patch || {})
      return Promise.resolve(found || null)
    },
    remove: function (id) {
      store.calls.push(["remove", id])
      const i = data.findIndex(function (r) { return r.id === id })
      if (i >= 0) data.splice(i, 1)
      return Promise.resolve(i >= 0)
    },
    getPhotoUrls: function (id) {
      store.calls.push(["getPhotoUrls", id])
      return Promise.resolve([])
    }
  }
  return store
}

function load (opts) { return harness.loadCore("shared/features/trip/trips").create(opts) }

test("view() 按日期倒序分组，返回月份标签与列表条目", function () {
  const store = fakeTripStore([
    { id: "t1", title: "杭州", date: "2026-10-01", location: "西湖", createdAt: 1 },
    { id: "t2", title: "成都", date: "2026-11-01", location: "宽窄巷子", createdAt: 2 }
  ])
  const vm = load({ store: store }).view()
  assert.equal(vm.total, 2)
  assert.equal(vm.groups.length, 2)
  assert.equal(vm.groups[0].label, "2026年11月")
  assert.equal(vm.groups[0].items[0].title, "成都")
  assert.equal(vm.groups[0].items[0].dateShort, "2026.11.1")
  assert.equal(vm.groups[1].items[0].title, "杭州")
})

test("view() 同日按 createdAt 倒序，且每次返回全新对象", function () {
  const store = fakeTripStore([
    { id: "t1", title: "早", date: "2026-11-01", createdAt: 1 },
    { id: "t2", title: "晚", date: "2026-11-01", createdAt: 2 }
  ])
  const core = load({ store: store })
  const vm = core.view()
  assert.equal(vm.groups.length, 1)
  assert.equal(vm.groups[0].items[0].title, "晚", "同日应按创建时间倒序")
  assert.notStrictEqual(vm, core.view())
  assert.notStrictEqual(vm.groups, core.view().groups)
  vm.groups[0].items[0].title = "被改了"
  assert.equal(core.view().groups[0].items[0].title, "晚", "外部改视图不应污染内部")
})

test("remove() 走真实 store.remove 并刷新视图", async function () {
  const store = fakeTripStore([
    { id: "t1", title: "杭州", date: "2026-10-01" },
    { id: "t2", title: "成都", date: "2026-11-01" }
  ])
  const core = load({ store: store })
  const vm = await core.remove("t2")
  assert.equal(vm.total, 1)
  assert.equal(vm.groups[0].items[0].title, "杭州")
  assert.deepEqual(store.calls[0], ["remove", "t2"])
})

test("create() 缺少 store 时抛中文错误", function () {
  assert.throws(function () { load({}) }, /trips 核心需要注入 store/)
})
