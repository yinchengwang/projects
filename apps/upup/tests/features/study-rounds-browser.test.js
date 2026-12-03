"use strict"
/** study/rounds 功能类：browser 注入 ui/api（页面已退役，功能类可测） */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const ui = require("../../client/study/ui.js")

test("mount 渲染轮次表，勾选复选框走 PATCH 写回", async function () {
  const calls = []
  const api = {
    getJson: function (p) { calls.push(p); return Promise.resolve({ rounds: [{ id: "r1", title: "第一轮", items: [{ id: "i1", title: "条目一", status: "todo" }] }] }) },
  }
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/rounds")
  const patches = []
  const handle = bridge.mount(container, {
    api: api, ui: ui, Core: harness.loadCore("shared/features/study/rounds"),
    patchApi: function (p, b) { patches.push({ path: p, body: b }); return Promise.resolve({ diff: "+done" }) },
  })
  await handle.load()
  assert.equal(calls[0], "/study/api/rounds")
  const boxes = []
  function walk (n) {
    if (n.tagName === "INPUT" && (n.attributes || {}).type === "checkbox") boxes.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(container)
  assert.equal(boxes.length, 1)
  boxes[0].checked = true
  boxes[0].fire("change")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.equal(patches[0].path, "/study/api/rounds/r1/items/i1")
  assert.equal(patches[0].body.status, "done")
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/rounds")
  const c = global.document.createElement("div")
  assert.throws(function () { bridge.mount(c, { ui: ui }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(c, { api: {} }) }, /需要注入 ui/)
})
