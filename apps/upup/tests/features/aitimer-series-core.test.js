"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function load (opts) { return harness.loadCore("shared/features/aitimer/series").create(opts) }

const INDEX = {
  collections: [
    { id: "briefing", name: "简报", docs: [{ id: "b1", title: "B1" }] },
    {
      id: "learn", name: "每日一特性",
      docs: [{
        id: "series-x", name: "**X** 系列", desc: "`pg-hot` 相关",
        docs: [
          { id: "x1", title: "X1", date: "2026-12-01", isIndex: true, meta: { difficulty: "easy", status: "done", tags: ["ai"] } },
          { id: "x2", title: "X2", date: "2026-12-02", meta: { difficulty: "hard", tags: ["db"] } }
        ]
      }]
    }
  ]
}

test("view() 在索引里找系列并列出文档，标题/简介剥掉 markdown 标记", function () {
  const vm = load({ seriesId: "series-x", index: INDEX }).view()
  assert.equal(vm.series.id, "series-x")
  assert.equal(vm.series.name, "X 系列")
  assert.equal(vm.series.desc, "pg-hot 相关")
  assert.equal(vm.docs.length, 2)
  assert.equal(vm.docs[0].title, "X1")
  assert.equal(vm.docs[0].isIndex, true)
  assert.deepEqual(vm.docs[0].meta.tags, ["ai"])
})

test("findSeries 找不到时 series=null、docs=[]，不抛错", function () {
  const vm = load({ seriesId: "nope", index: INDEX }).view()
  assert.equal(vm.series, null)
  assert.deepEqual(vm.docs, [])
})

test("缺 seriesId 时 view 返回空态、error 由 refresh 给出", async function () {
  const core = load({ index: INDEX })
  assert.equal(core.view().series, null)
  const vm = await core.refresh()
  assert.match(vm.error, /缺少 series id/)
})

test("refresh() 走注入 api.getIndex 拉索引，seriesId 可传入", async function () {
  const calls = []
  const api = {
    getIndex: function () {
      calls.push("getIndex")
      return Promise.resolve(INDEX)
    }
  }
  const vm = await load({ api: api, seriesId: "series-x" }).refresh()
  assert.equal(vm.series.id, "series-x")
  assert.deepEqual(calls, ["getIndex"])
})

test("view() 每次返回全新对象，外部改 docs 不污染内部", function () {
  const core = load({ seriesId: "series-x", index: INDEX })
  const vm = core.view()
  assert.notStrictEqual(vm, core.view())
  assert.notStrictEqual(vm.docs, core.view().docs)
  vm.docs[0].title = "外部"
  assert.equal(core.view().docs[0].title, "X1")
})

test("api.getIndex 失败时保留 error，不抛错", async function () {
  const core = load({
    api: { getIndex: function () { return Promise.reject(new Error("读不到索引")) } },
    seriesId: "series-x"
  })
  const vm = await core.refresh()
  assert.match(vm.error, /读不到索引/)
  assert.equal(vm.series, null)
})

test("缺 index 且缺 api 时抛中文错误", function () {
  assert.throws(function () { load({ seriesId: "series-x" }) }, /series 核心需要注入 index 或 api/)
})
