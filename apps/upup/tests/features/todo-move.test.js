"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

test("同一 store 挂两个容器：一处勾选，另一处 refresh 后同步", function () {
  const store = fakes.createFakeListStore([
    { id: "t1", title: "写代码", done: false, priority: "med" }
  ])
  const bridge = harness.loadBrowser("shared/features/todo")
  const c1 = global.document.createElement("div")
  const c2 = global.document.createElement("div")
  const h1 = bridge.mount(c1, { store: store })
  const h2 = bridge.mount(c2, { store: store })

  const check = findFirst(c1, "wb-check")
  check.fire("click", { currentTarget: { dataset: { id: "t1" } } })
  assert.equal(store.find("t1").done, true)
  h2.refresh()
  const doneCheck = findFirst(c2, "wb-check")
  assert.ok(doneCheck.className.indexOf("is-done") >= 0, "第二个容器应同步为已完成")
})

test("两个容器互不干扰卸载", function () {
  const store = fakes.createFakeListStore([
    { id: "t1", title: "写代码", done: false, priority: "med" }
  ])
  const bridge = harness.loadBrowser("shared/features/todo")
  const c1 = global.document.createElement("div")
  const c2 = global.document.createElement("div")
  const h1 = bridge.mount(c1, { store: store })
  const h2 = bridge.mount(c2, { store: store })
  h1.unmount()
  assert.equal(c1.children.length, 0)
  assert.ok(c2.children.length > 0, "另一个容器不应被影响")
  h2.unmount()
})

function findFirst (node, cls) {
  if (node.className && node.className.indexOf(cls) >= 0) return node
  for (const child of (node.children || [])) {
    const found = findFirst(child, cls)
    if (found) return found
  }
  return null
}
