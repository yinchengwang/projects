"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function fakeStore () {
  return {
    added: [],
    add: function (payload) {
      this.added.push(payload)
      return Promise.resolve(Object.assign({ id: "t1" }, payload))
    }
  }
}

function load (opts) { return harness.loadCore("shared/features/trip/new-trip").create(opts) }

test("add() 把表单字段转成真实 store.add 的 payload，标签按逗号分隔", async function () {
  const store = fakeStore()
  const core = load({ store: store })
  const rec = await core.add({
    title: "  杭州  ", date: "2026-11-20", location: "西湖",
    weather: "晴", companions: "家人", tagsText: "出差, 亲子，周末",
    notes: " 玩得开心 ", photos: [{ photoId: "p1", blob: {} }]
  })
  assert.equal(rec.id, "t1")
  assert.equal(store.added.length, 1)
  const p = store.added[0]
  assert.equal(p.title, "杭州")
  assert.equal(p.date, "2026-11-20")
  assert.deepEqual(p.tags, ["出差", "亲子", "周末"])
  assert.equal(p.notes, "玩得开心")
  assert.equal(p.photos.length, 1, "照片字节只从 browser 透传，core 不处理")
})

test("add() 标题或日期为空时拒绝写入", async function () {
  const store = fakeStore()
  const core = load({ store: store })
  await core.add({ title: "", date: "2026-11-20" })
  await core.add({ title: "杭州", date: "  " })
  assert.equal(store.added.length, 0)
})

test("tags 为空时返回空数组，photos 省略时返回空数组", async function () {
  const store = fakeStore()
  await load({ store: store }).add({ title: "杭州", date: "2026-11-20" })
  assert.deepEqual(store.added[0].tags, [])
  assert.deepEqual(store.added[0].photos, [])
})

test("缺 store 时抛中文错误", function () {
  assert.throws(function () { load({}) }, /new-trip 核心需要注入 store/)
})
