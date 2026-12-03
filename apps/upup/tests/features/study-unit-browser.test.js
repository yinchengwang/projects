"use strict"
/** study/unit 功能类：browser 注入 ui/api */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const ui = require("../../client/study/ui.js")

function findByClass (node, cls) {
  function walk (n) {
    if (n.className && n.className.split(/\s+/).indexOf(cls) !== -1) return n
    for (const c of (n.children || [])) { const f = walk(c); if (f) return f }
    return null
  }
  return walk(node)
}

/**
 * 按属性语义查找（不用 children[i] 硬路径：布局一改数字就全错）。
 * @param {object} node 根节点
 * @param {string} name 属性名
 * @param {string} value 属性值
 * @returns {object|null}
 */
function findByAttr (node, name, value) {
  function walk (n) {
    if (n.attributes && n.attributes[name] === value) return n
    for (const c of (n.children || [])) { const f = walk(c); if (f) return f }
    return null
  }
  return walk(node)
}

const PAYLOAD = {
  unit: { id: "db:mvcc", title: "MVCC", track: "database", kind: "card", entry: { graded: "script" }, asserts: [] },
  statement_html: "<p>正文</p>",
}

test("mount 渲染左右两栏，load 后五种动作按钮就位", async function () {
  const calls = []
  const api = {
    getJson: function (path) { calls.push(path); return Promise.resolve(PAYLOAD) },
    postJson: function (path, body) { calls.push({ path: path, body: body }); return Promise.resolve({ verdict: "pass", passed: 1, total: 1, durationMs: 10, stdout: "", text: "ok" }) },
  }
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/unit")
  const handle = bridge.mount(container, { api: api, ui: ui, Core: harness.loadCore("shared/features/study/unit") })
  await handle.load("db:mvcc")
  assert.equal(calls[0], "/study/api/units/db%3Amvcc")
  assert.ok(findByClass(container, "unit-layout"))
  assert.ok(findByClass(container, "unit-col-read"))
  assert.ok(findByClass(container, "unit-col-do"))
  assert.ok(findByClass(container, "unit-result"))
  // 语义查找：按 id 找「运行断言」按钮，不靠 children[i] 硬路径
  const run = findByAttr(container, "id", "unit-run")
  assert.ok(run, "运行断言按钮存在")
  assert.equal(run.textContent, "运行断言")
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/unit")
  const c = global.document.createElement("div")
  assert.throws(function () { bridge.mount(c, { ui: ui }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(c, { api: {} }) }, /需要注入 ui/)
})
