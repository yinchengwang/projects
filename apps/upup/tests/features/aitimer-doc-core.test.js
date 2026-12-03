"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function load (opts) { return harness.loadCore("shared/features/aitimer/doc").create(opts) }

const DOC = {
  id: "briefing/2026-12-01",
  title: "**每日**简报",
  date: "2026-12-01",
  body: "# 标题\n\n正文第一段\n\n正文第二段",
  meta: { difficulty: `easy`, tags: ["ai", "daily"], links: ["https://example.com"] },
  size: 2048
}

test("view() 返回标题、日期与正文段落", function () {
  const vm = load({ doc: DOC }).view()
  assert.equal(vm.title, "每日简报", "标题应剥掉 markdown 标记")
  assert.equal(vm.date, "2026-12-01")
  assert.ok(vm.body.indexOf("正文") >= 0)
  assert.equal(vm.id, DOC.id)
  assert.equal(vm.sizeText, "2.0 KB")
})

test("view() 每次返回全新对象，外部改 map 不污染内部", function () {
  const core = load({ doc: DOC })
  const vm = core.view()
  assert.notStrictEqual(vm, core.view())
  assert.notStrictEqual(vm.meta, core.view().meta)
  vm.meta.tags.push("外部")
  assert.equal(core.view().meta.tags.length, 2)
})

test("locate() 扁平集合按数组顺序算前后篇", function () {
  const index = {
    collections: [{
      id: "briefing", name: "简报",
      docs: [{ id: "a", title: "A" }, { id: "b", title: "B" }, { id: "c", title: "C" }]
    }]
  }
  const vm = load({ doc: { id: "b", title: "B", body: "正文" }, index: index }).view()
  assert.equal(vm.collectionName, "简报")
  assert.deepEqual(vm.prev, { id: "a", title: "A" })
  assert.deepEqual(vm.next, { id: "c", title: "C" })
})

test("locate() 系列集合：系列首页跳到首篇，系列内按内部顺序", function () {
  const index = {
    collections: [{
      id: "learn", name: "每日一特性",
      docs: [{
        id: "series-x", name: "**X** 系列", docs: [
          { id: "x1", title: "X1" }, { id: "x2", title: "X2" }
        ]
      }]
    }]
  }
  const seriesVm = load({
    doc: { id: "series-x", title: "X 系列", body: "系列正文" }, index: index
  }).view()
  assert.equal(seriesVm.collectionName, "每日一特性")
  assert.deepEqual(seriesVm.next, { id: "x1", title: "X1" })
  const inner = load({
    doc: { id: "x2", title: "X2", body: "正文" }, index: index
  }).view()
  assert.deepEqual(inner.prev, { id: "x1", title: "X1" })
  assert.equal(inner.next, null)
})

test("view() 缺 doc 时给出空态而不是抛错", function () {
  const vm = load({}).view()
  assert.equal(vm.title, "")
  assert.equal(vm.body, "")
  assert.equal(vm.doc, null)
})

test("loadDoc() 走注入 api 的 getDoc，异步拉正文", async function () {
  const calls = []
  const api = {
    getDoc: function (id) {
      calls.push(["getDoc", id])
      return Promise.resolve({ doc: { id: id, title: "异步文档", date: "2026-12-02", body: "异步正文" } })
    },
    getIndex: function () { return Promise.resolve({ collections: [] }) }
  }
  const core = load({ api: api, docId: "d1" })
  const vm = await core.loadDoc("d1")
  assert.equal(vm.title, "异步文档")
  assert.deepEqual(calls, [["getDoc", "d1"]])
})

test("传入没有 getDoc 的 api 时抛中文错误", function () {
  assert.throws(function () { load({ docId: "d1", api: { getIndex: function () {} } }) },
    /doc 核心需要注入 doc 或 api/)
})

test("getDoc 失败时 loadDoc 不抛出，返回带 error 的可用 vm", async function () {
  const core = load({
    api: { getDoc: function () { return Promise.reject(new Error("读盘失败")) } },
    docId: "d1"
  })
  const vm = await core.loadDoc("d1")
  assert.equal(vm.error, "读盘失败")
  assert.equal(vm.body, "", "正文为空但视图可用（页面不崩）")
})
