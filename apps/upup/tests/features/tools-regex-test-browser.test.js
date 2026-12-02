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

test("mount 渲染正则输入、文本输入、flags、运行按钮与输出区", function () {
  const r = mountTool("regex-test")
  assert.equal(findByClass(r.container, "wb-output") !== null, true)
  assert.equal(collectByAction(r.container, "run").length, 1)
  assert.equal(collectByAction(r.container, "flag-g").length, 1)
  assert.equal(findByClass(r.container, "wb-textarea") !== null, true)
  const areas = collectByClass(r.container, "wb-textarea")
  assert.equal(areas.length, 2, "应有正则与文本两个输入框")
})

test("输入正则与文本后运行，输出区显示命中次数", function () {
  const r = mountTool("regex-test")
  const areas = collectByClass(r.container, "wb-textarea")
  areas[0].value = "\\d+"
  areas[1].value = "a1b22c333"
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.match(findByClass(r.container, "wb-output").textContent, /命中 3 处/)
})

test("点击 g flag 后运行，只命中一次", function () {
  const r = mountTool("regex-test")
  const areas = collectByClass(r.container, "wb-textarea")
  areas[0].value = "\\d+"
  areas[1].value = "a1b22"
  collectByAction(r.container, "flag-g")[0].fire("click", {})
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.match(findByClass(r.container, "wb-output").textContent, /命中 1 处/)
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const r = mountTool("regex-test")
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
