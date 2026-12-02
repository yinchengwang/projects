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

test("mount 渲染面板结构与运行按钮", function () {
  const r = mountTool("json-minify")
  assert.equal(findByClass(r.container, "wb-tool-panel") !== null, true)
  assert.equal(findByClass(r.container, "wb-textarea") !== null, true)
  assert.equal(findByClass(r.container, "wb-output") !== null, true)
  const buttons = collectByAction(r.container, "run")
  assert.equal(buttons.length, 1)
})

test("输入后点击运行，输出区显示压缩结果", function () {
  const r = mountTool("json-minify")
  findByClass(r.container, "wb-textarea").value = '{ "a" : 1 }'
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.equal(findByClass(r.container, "wb-output").textContent, '{"a":1}')
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const r = mountTool("json-minify")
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
