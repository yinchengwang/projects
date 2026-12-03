"use strict"
/** study/answer 功能类：browser 注入 ui/api（页面已退役，功能类可测） */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const ui = require("../../client/study/ui.js")

test("mount 渲染题面与代码卡，load 后打真实端点", async function () {
  const calls = []
  const api = {
    // 真实单元详情响应：{unit, statement_html, cases}
    getJson: function (path) { calls.push(path); return Promise.resolve({ unit: { id: "lc1", title: "两数之和", kind: "problem" }, statement_html: "题面文本", cases: { total: 2, sample: [] } }) },
    postJson: function (path, body) { calls.push({ path: path, body: body }); return Promise.resolve({ verdict: "pass" }) },
  }
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/answer")
  const handle = bridge.mount(container, { api: api, ui: ui, Core: harness.loadCore("shared/features/study/answer") })
  await handle.load("lc1")
  assert.equal(calls[0], "/study/api/units/lc1")
  assert.equal(container.children.length, 3)
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/answer")
  const c = global.document.createElement("div")
  assert.throws(function () { bridge.mount(c, { ui: ui }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(c, { api: {} }) }, /需要注入 ui/)
})
