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

test("mount 渲染输入、当前时间戳按钮、运行按钮与输出区", function () {
  const r = mountTool("timestamp")
  assert.equal(findByClass(r.container, "wb-textarea") !== null, true)
  assert.equal(findByClass(r.container, "wb-output") !== null, true)
  assert.equal(collectByAction(r.container, "run").length, 1)
  assert.equal(collectByAction(r.container, "now").length, 1)
})

test("输入时间戳后运行，输出区显示日期与换算时间戳", function () {
  const r = mountTool("timestamp")
  findByClass(r.container, "wb-textarea").value = "1700000000000"
  collectByAction(r.container, "run")[0].fire("click", {})
  const text = findByClass(r.container, "wb-output").textContent
  assert.ok(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/.test(text))
  assert.ok(text.indexOf("1700000000") >= 0)
})

test("点击当前时间戳按钮填入毫秒，运行得到日期", function () {
  const r = mountTool("timestamp")
  collectByAction(r.container, "now")[0].fire("click", {})
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.ok(/\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/.test(findByClass(r.container, "wb-output").textContent))
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const r = mountTool("timestamp")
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
