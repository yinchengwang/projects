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

test("mount 渲染输入、模式切换、运行按钮与输出区", function () {
  const r = mountTool("color")
  assert.equal(findByClass(r.container, "wb-textarea") !== null, true)
  assert.equal(findByClass(r.container, "wb-output") !== null, true)
  assert.equal(collectByAction(r.container, "run").length, 1)
})

test("默认 toRgb 模式运行，输出 rgb 文本", function () {
  const r = mountTool("color")
  findByClass(r.container, "wb-textarea").value = "#0284C7"
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.equal(findByClass(r.container, "wb-output").textContent, "rgb(2, 132, 199)")
})

test("切换 toHex 模式运行，输出 HEX", function () {
  const r = mountTool("color")
  findByClass(r.container, "wb-textarea").value = "rgb(2, 132, 199)"
  collectByAction(r.container, "mode-toHex")[0].fire("click", {})
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.equal(findByClass(r.container, "wb-output").textContent.toLowerCase(), "#0284c7")
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const r = mountTool("color")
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
