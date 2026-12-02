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

test("mount 渲染生成按钮与输出区", function () {
  const r = mountTool("uuid")
  assert.equal(findByClass(r.container, "wb-output") !== null, true)
  assert.equal(collectByAction(r.container, "generate").length, 1)
})

test("点击生成按钮，输出区显示合法 UUID", function () {
  const r = mountTool("uuid")
  collectByAction(r.container, "generate")[0].fire("click", {})
  const text = findByClass(r.container, "wb-output").textContent
  assert.match(text, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
})

test("连续两次生成得到不同值", function () {
  const r = mountTool("uuid")
  collectByAction(r.container, "generate")[0].fire("click", {})
  const first = findByClass(r.container, "wb-output").textContent
  collectByAction(r.container, "generate")[0].fire("click", {})
  assert.notEqual(findByClass(r.container, "wb-output").textContent, first)
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const r = mountTool("uuid")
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
