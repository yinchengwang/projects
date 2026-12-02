"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const template = require("../../shared/features/tools/_shared/browser-template.js")
const findByClass = template.findByClass

function mountTool (feature) {
  const bridge = harness.loadBrowser("shared/features/tools/" + feature)
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, {})
  return { handle: handle, container: container }
}

test("mount 渲染双侧输入、运行按钮与输出区", function () {
  const r = mountTool("diff")
  const areas = collectByClass(r.container, "wb-textarea")
  assert.equal(areas.length, 2)
  assert.equal(findByClass(r.container, "wb-output") !== null, true)
  assert.equal(collectByAction(r.container, "run").length, 1)
})

test("输入两段文本后运行，输出区显示差异", function () {
  const r = mountTool("diff")
  const areas = collectByClass(r.container, "wb-textarea")
  areas[0].value = "abc"
  areas[1].value = "abd"
  collectByAction(r.container, "run")[0].fire("click", {})
  const text = findByClass(r.container, "wb-output").textContent
  assert.match(text, /\+ d/)
  assert.match(text, /- c/)
})

test("两侧相同时输出原文行", function () {
  const r = mountTool("diff")
  const areas = collectByClass(r.container, "wb-textarea")
  areas[0].value = "abc"
  areas[1].value = "abc"
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.equal(findByClass(r.container, "wb-output").textContent, "  abc")
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const r = mountTool("diff")
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})

function collectByAction (node, action) {
  const out = []
  function walk (n) {
    if (n.attributes && n.attributes["data-action"] === action) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}
