"use strict"
/** study/unit 功能类：core 测试（含五种动作端点与纯函数） */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function fakeApi (payload) {
  const calls = []
  return {
    calls: calls,
    getJson: function (path) { calls.push({ path: path }); return Promise.resolve(payload[path] || {}) },
    postJson: function (path, body) { calls.push({ path: path, body: body }); return Promise.resolve({ ok: true, text: "回复", lastAt: "2026-12-03" }) },
  }
}

const PAYLOAD = {
  "/study/api/units/db%3Amvcc": {
    unit: {
      id: "db:mvcc", title: "MVCC", track: "database", kind: "card", status: "todo",
      entry: { graded: "script", script: "units/database/mvcc.assert.py", language: "python" },
      asserts: [{}, {}, {}], topics: ["事务"],
    },
    statement_html: "<p>正文 <strong>加粗</strong></p>",
    cases: { total: 12, sample: [] },
  },
}

test("buildUnitView/parseHtmlNodes/splitDemoOutput 是纯函数", function () {
  const core = harness.loadCore("shared/features/study/unit")
  const v = core.buildUnitView(PAYLOAD["/study/api/units/db%3Amvcc"].unit, "<p>正文</p>", { total: 12 })
  assert.equal(v.assertCount, 12)
  assert.equal(v.kindLabel, "知识卡")
  assert.equal(v.trackLabel, "数据库")
  const nodes = core.parseHtmlNodes("<p>Hi &amp; bye</p>")
  assert.equal(nodes[0].tag, "p")
  assert.equal(nodes[0].children[0].text, "Hi & bye")
  const split = core.splitDemoOutput("开头\n─── demo 输出开始 ───\nHELLO\n─── demo 输出结束 ───\n结束")
  assert.equal(split.hasMarkers, true)
  assert.equal(split.demoOutput, "HELLO")
  assert.equal(split.rest, "开头\n\n结束")
})

test("load 与 judge/ask/deepen/complete 打真实端点", async function () {
  const api = fakeApi(PAYLOAD)
  const core = harness.loadCore("shared/features/study/unit").create({ api: api })
  const vm = await core.load("db:mvcc")
  assert.equal(vm.title, "MVCC")
  assert.ok(vm.statementNodes.length > 0)
  await core.judge({ code: "print(1)" })
  assert.deepEqual(api.calls[0], { path: "/study/api/units/db%3Amvcc" })
  assert.deepEqual(api.calls[1], { path: "/study/api/units/db%3Amvcc/judge", body: { code: "print(1)", language: "python" } })
  await core.ask()
  assert.deepEqual(api.calls[2], { path: "/study/api/units/db%3Amvcc/ask", body: {} })
  await core.deepen("为什么")
  assert.deepEqual(api.calls[3], { path: "/study/api/units/db%3Amvcc/deepen", body: { question: "为什么" } })
  await core.complete()
  assert.deepEqual(api.calls[4], { path: "/study/api/units/db%3Amvcc/complete", body: {} })
  assert.ok(core.view().doneText.indexOf("已标记完成") !== -1)
})

test("缺 api 报错；无 id 时 load 返回中文错误；view() 每次新对象", async function () {
  const create = harness.loadCore("shared/features/study/unit").create
  assert.throws(function () { create({}) }, /需要注入 api/)
  const core = create({ api: fakeApi(PAYLOAD) })
  const vm = await core.load("")
  assert.ok(vm.error.indexOf("地址里没有单元编号") !== -1)
  assert.notStrictEqual(core.view(), core.view())
})
