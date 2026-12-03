"use strict"
/** study/today 功能类：browser 注入 ui/api */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const ui = require("../../client/study/ui.js")

function findText (node, text) {
  function walk (n) {
    if (n._text && String(n._text).indexOf(text) !== -1) return true
    return (n.children || []).some(walk)
  }
  return walk(node)
}

test("mount 渲染下一题/进度/健康三块，load 后取真实端点", async function () {
  const calls = []
  const api = {
    getJson: function (path) {
      calls.push(path)
      if (path === "/study/api/next") return Promise.resolve({ action: { kind: "review", title: "题一", estimatedMinutes: 5 }, reviewQueueLength: 2 })
      if (path === "/study/api/progress") return Promise.resolve({ solved: 1, reviewed: 1, quota: { questions: 2, limitQuestions: 10 } })
      return Promise.resolve({ learning: { ok: false, reason: "纯本地" }, bank: { problemCount: 3 } })
    },
  }
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/today")
  const handle = bridge.mount(container, { api: api, ui: ui, Core: harness.loadCore("shared/features/study/today") })
  await handle.load()
  assert.deepEqual(calls, ["/study/api/next", "/study/api/progress", "/study/api/health"])
  assert.ok(findText(container, "今天该做什么"))
  assert.ok(findText(container, "题一"))
  assert.ok(findText(container, "今日进度"))
  assert.ok(findText(container, "运行状态"))
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/today")
  const c = global.document.createElement("div")
  assert.throws(function () { bridge.mount(c, { ui: ui }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(c, { api: {} }) }, /需要注入 ui/)
})
