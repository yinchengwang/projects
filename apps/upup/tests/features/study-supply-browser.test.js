"use strict"
/** study/supply 功能类：browser 注入 ui/api */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const ui = require("../../client/study/ui.js")

const STATUS = {
  tracks: [{ track: "database", total: 3, todo: 1, draft: 1, verified: 1, rejected: 0 }],
  gaps: [{ id: "db:x", title: "X", track: "database", missing: ["asserts"] }],
  reviewable: [{ id: "db:v", title: "V" }],
  warnings: [],
}

test("mount 渲染供给五块，抽检按钮走 POST 写回", async function () {
  const calls = []
  const api = {
    getJson: function (p) { calls.push(p); return Promise.resolve(STATUS) },
    postJson: function (p, b) { calls.push({ path: p, body: b }); return Promise.resolve({ ok: true }) },
  }
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/supply")
  const handle = bridge.mount(container, { api: api, ui: ui, Core: harness.loadCore("shared/features/study/supply") })
  await handle.load()
  assert.equal(calls[0], "/study/api/supply/status")
  assert.equal(container.children.length, 7)
  const buttons = []
  function walk (n) { if (n.tagName === "BUTTON") buttons.push(n); (n.children || []).forEach(walk) }
  walk(container)
  assert.equal(buttons.length, 4)
  buttons[1].fire("click")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.equal(calls[1].path, "/study/api/supply/review/db%3Av")
  assert.equal(calls[1].body.passed, false)
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/supply")
  const c = global.document.createElement("div")
  assert.throws(function () { bridge.mount(c, { ui: ui }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(c, { api: {} }) }, /需要注入 ui/)
})
