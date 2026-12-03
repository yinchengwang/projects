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

test("mount 渲染标题、日期与正文容器，class 沿用源页面", function () {
  const container = global.document.createElement("div")
  const mdBlock = function (md) {
    const node = global.document.createElement("div")
    node.className = "aitimer-md"
    node.textContent = String(md || "")
    return node
  }
  const handle = harness.loadBrowser("shared/features/aitimer/doc").mount(container, {
    doc: { id: "d1", title: "每日简报", date: "2026-12-01", body: "正文", size: 2048 },
    mdBlock: mdBlock
  })
  assert.equal(collectByClass(container, "aitimer-page").length, 1)
  assert.equal(collectByClass(container, "aitimer-md").length, 1)
  assert.match(container.textContent, /每日简报/)
  assert.match(container.textContent, /2026-12-01/)
  assert.ok(handle.core.view().bodyHtml)
})

test("前后篇链接由 core 导航数据生成，unmount 清空", function () {
  const container = global.document.createElement("div")
  const index = {
    collections: [{ id: "briefing", name: "简报", docs: [
      { id: "a", title: "A" }, { id: "b", title: "B" }, { id: "c", title: "C" }
    ] }]
  }
  const handle = harness.loadBrowser("shared/features/aitimer/doc").mount(container, {
    doc: { id: "b", title: "B", body: "正文" }, index: index,
    mdBlock: function () { return global.document.createElement("div") }
  })
  const links = collectByClass(container, "aitimer-nav-link")
  const texts = links.map(function (n) { return n.textContent })
  assert.ok(texts.some(function (t) { return t.indexOf("上一篇") >= 0 }))
  assert.ok(texts.some(function (t) { return t.indexOf("下一篇") >= 0 }))
  handle.unmount()
  assert.equal(container.children.length, 0)
})
