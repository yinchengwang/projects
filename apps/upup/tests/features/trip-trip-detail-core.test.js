"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function fakeStore (record) {
  return {
    calls: [],
    get: function (id) {
      this.calls.push(["get", id])
      return Promise.resolve(record ? Object.assign({}, record) : null)
    },
    update: function (id, patch) {
      this.calls.push(["update", id, patch])
      return Promise.resolve(Object.assign({}, record || {}, patch || {}))
    },
    getPhotoUrls: function (id) {
      this.calls.push(["getPhotoUrls", id])
      return Promise.resolve([{ photoId: "p1", url: "blob:fake" }])
    }
  }
}

const RECORD = {
  id: "t1", title: "成都", date: "2026-11-01", location: "宽窄巷子",
  weather: "晴", companions: "朋友", notes: "很好", tags: ["旅行", "美食"], photoIds: ["p1"]
}

function load (opts) { return harness.loadCore("shared/features/trip/trip-detail").create(opts) }

test("load(id) 走真实 get 与 getPhotoUrls，组装详情视图", async function () {
  const store = fakeStore(RECORD)
  const vm = await load({ store: store }).load("t1")
  assert.equal(vm.trip.title, "成都")
  assert.equal(vm.trip.dateText, "2026年11月1日")
  assert.equal(vm.trip.tagsText, "旅行 美食")
  assert.deepEqual(vm.photos, [{ photoId: "p1", url: "blob:fake" }])
  assert.deepEqual(store.calls, [["get", "t1"], ["getPhotoUrls", "t1"]])
})

test("load(id) 记录不存在时返回空详情，照片列表为空", async function () {
  const vm = await load({ store: fakeStore(null) }).load("nope")
  assert.equal(vm.trip, null)
  assert.deepEqual(vm.photos, [])
})

test("update(id, patch) 走真实 store.update 并返回新视图", async function () {
  const store = fakeStore(RECORD)
  const vm = await load({ store: store }).update("t1", { title: "成都 2" })
  assert.equal(vm.trip.title, "成都 2")
  assert.deepEqual(store.calls[0], ["update", "t1", { title: "成都 2" }])
})

test("view() 每次返回全新对象，外部改 tags 不污染内部", async function () {
  const core = load({ store: fakeStore(RECORD) })
  await core.load("t1")
  const vm = core.view()
  assert.notStrictEqual(vm, core.view())
  vm.trip.title = "外部"
  assert.equal(core.view().trip.title, "成都")
})

test("缺 store 时抛中文错误", function () {
  assert.throws(function () { load({}) }, /trip-detail 核心需要注入 store/)
})

test("store.get 失败时 load 不抛出，返回带 error 的可用 vm", async function () {
  const store = {
    get: function () { return Promise.reject(new Error("存储挂了")) },
    update: function () { return Promise.reject(new Error("写入挂了")) },
    getPhotoUrls: function () { return Promise.resolve([]) }
  }
  const core = load({ store: store })
  const vm = await core.load("t1")
  assert.equal(vm.error, "存储挂了")
  assert.equal(vm.trip, null)
  const updated = await core.update("t1", { title: "x" })
  assert.equal(updated.error, "写入挂了")
})
