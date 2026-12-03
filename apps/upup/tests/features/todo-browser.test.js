"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

function mountWith (items, opts) {
  const store = fakes.createFakeListStore(items)
  const bridge = harness.loadBrowser("shared/features/todo")
  const c = dom.install().nodes
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染出待办行、优先级按钮与操作按钮", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  const rows = collectByClass(r.container, "wb-todo-row")
  assert.ok(rows.length >= 1, "应渲染至少一条待办行")
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("写代码") >= 0, "应渲染标题")
  assert.ok(texts.indexOf("中") >= 0, "应渲染优先级文案")
  assert.ok(texts.indexOf("添加待办") >= 0, "应有添加按钮")
})

test("点击勾选按钮：store 里 done 变 true，DOM 出现 is-done", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  const check = findByClass(r.container, "wb-check")
  assert.ok(check, "应找到勾选按钮")
  check.fire("click", { currentTarget: { dataset: { id: "t1" } } })
  assert.equal(r.store.find("t1").done, true)
  assert.ok(findByClass(r.container, "wb-check").className.indexOf("is-done") >= 0)
})

test("点击优先级按钮：priority 循环高→中→低", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "high" }])
  const btn = findByClass(r.container, "wb-priority")
  btn.fire("click", { currentTarget: { dataset: { id: "t1" } } })
  assert.equal(r.store.find("t1").priority, "med")
})

test("unmount 后容器清空，且 refresh 不再重绘", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})

/** 收集子树里的文本 */
function collectText (node) {
  const out = []
  function walk (n) {
    if (n._text) out.push(String(n._text))
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

/** 深度查找第一个 className 含给定 class 的节点 */
function findByClass (node, cls) {
  const list = collectByClass(node, cls)
  return list.length ? list[0] : null
}

/** 深度收集所有 className 含给定 class 的节点 */
function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (n.className && n.className.indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

test("添加待办后通过 setShowAll 展开（browser 不再直接改 core.state）", async function () {
  const r = mountWith([{ id: "t1", title: "第一项", done: false, priority: "med" }])
  const core = r.handle.core
  assert.equal(typeof core.setShowAll, "function", "core 应暴露 setShowAll")
  assert.equal(core.view().showAll, false)
  const toggled = core.setShowAll(true)
  assert.equal(toggled.showAll, true)
  assert.equal(core.view().showAll, true)
  assert.equal(core.setShowAll(false).showAll, false)
  r.handle.unmount()
})
