"use strict"
/** study/settings 功能类：browser 注入 ui/api */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const ui = require("../../client/study/ui.js")

const SETTINGS = {
  session: { default_count: 4, min_count: 1, max_count: 10 },
  review: { count_trigger_k: 5 },
  tracks: [{ code: "algorithm", label: "算法", weight: 0.5, enabled: true, unit_count: 10 }],
  env: { python: { ok: true, detail: "3.12" }, numpy: { ok: false, detail: "缺失" } },
}

test("mount 渲染四块设置，load 后打 GET，点保存打 PUT", async function () {
  const calls = []
  const api = {
    getJson: function (p) { calls.push(p); return Promise.resolve(SETTINGS) },
    putJson: function (p, b) { calls.push({ path: p, body: b }); return Promise.resolve({ ok: true }) },
  }
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/settings")
  const handle = bridge.mount(container, { api: api, ui: ui, Core: harness.loadCore("shared/features/study/settings") })
  await handle.load()
  assert.equal(calls[0], "/study/api/settings")
  assert.equal(container.children.length, 5)
  const buttons = []
  function walk (n) { if (n.tagName === "BUTTON") buttons.push(n); (n.children || []).forEach(walk) }
  walk(container)
  assert.equal(buttons.length, 1)
  buttons[0].fire("click")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.equal(calls[1].path, "/study/api/settings")
  assert.equal(calls[1].body.session_count, 4)
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/settings")
  const c = global.document.createElement("div")
  assert.throws(function () { bridge.mount(c, { ui: ui }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(c, { api: {} }) }, /需要注入 ui/)
})
