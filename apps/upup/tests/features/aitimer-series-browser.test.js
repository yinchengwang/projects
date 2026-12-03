"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

const INDEX = {
  collections: [{
    id: "learn", name: "每日一特性",
    docs: [{
      id: "series-x", name: "**X** 系列", desc: "`pg-hot` 相关",
      docs: [
        { id: "x1", title: "X1", date: "2026-12-01", isIndex: true, meta: { difficulty: "easy", status: "done", tags: ["ai"] } },
        { id: "x2", title: "X2", date: "2026-12-02", meta: { difficulty: "hard", tags: ["db"] } }
      ]
    }]
  }]
}

test("mount 渲染系列名与文章列表，class 沿用源页面", async function () {
  const container = global.document.createElement("div")
  const handle = harness.loadBrowser("shared/features/aitimer/series").mount(container, {
    seriesId: "series-x", index: INDEX
  })
  await handle.refresh()
  assert.equal(collectByClass(container, "aitimer-page").length, 1)
  assert.equal(collectByClass(container, "aitimer-item").length, 2)
  assert.match(container.textContent, /X 系列/)
  assert.match(container.textContent, /系列首页/)
  assert.match(container.textContent, /简单/)
  assert.ok(handle.core.view().docs)
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("找不到系列时渲染空态", function () {
  const container = global.document.createElement("div")
  harness.loadBrowser("shared/features/aitimer/series").mount(container, {
    seriesId: "nope", index: INDEX
  })
  assert.match(container.textContent, /找不到该领域系列/)
})

test("缺 seriesId 时 refresh 渲染错误态", async function () {
  const container = global.document.createElement("div")
  const handle = harness.loadBrowser("shared/features/aitimer/series").mount(container, { index: INDEX })
  await handle.refresh()
  assert.match(container.textContent, /缺少 series id/)
})
