"use strict"
/** study/review 功能类：browser 注入 ui/api（页面已退役，功能类可测） */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const ui = require("../../client/study/ui.js")

test("mount 渲染四档按钮，点按打真实 grade 端点", async function () {
  const calls = []
  const api = {
    getJson: function (p) { calls.push(p); return Promise.resolve({ action: { kind: "review", problemId: "lc1", title: "题一" }, reviewQueueLength: 1 }) },
    postJson: function (p, b) { calls.push({ path: p, body: b }); return Promise.resolve({ nextReviewAt: "2026-12-10", intervalDays: 7 }) },
  }
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/review")
  const handle = bridge.mount(container, { api: api, ui: ui, Core: harness.loadCore("shared/features/study/review") })
  await handle.load()
  assert.equal(calls[0], "/study/api/next")
  const buttons = []
  function walk (n) {
    if (n.tagName === "BUTTON") buttons.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(container)
  assert.equal(buttons.length, 4)
  buttons[3].fire("click")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.deepEqual(calls[1], { path: "/study/api/review/lc1/grade", body: { quality: 5 } })
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/review")
  const c = global.document.createElement("div")
  assert.throws(function () { bridge.mount(c, { ui: ui }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(c, { api: {} }) }, /需要注入 ui/)
})
