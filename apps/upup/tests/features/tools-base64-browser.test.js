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
  const r = mountTool("base64")
  assert.equal(findByClass(r.container, "wb-textarea") !== null, true)
  assert.equal(findByClass(r.container, "wb-output") !== null, true)
  assert.equal(collectByAction(r.container, "run").length, 1)
})

test("选择 encode 后运行，输出区显示编码结果", function () {
  const r = mountTool("base64")
  findByClass(r.container, "wb-textarea").value = "中文"
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.equal(findByClass(r.container, "wb-output").textContent, "5Lit5paH")
})

test("选择 decode 后运行，输出区显示解码结果", function () {
  const r = mountTool("base64")
  findByClass(r.container, "wb-textarea").value = "5Lit5paH"
  clickMode(r.container, "decode")
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.equal(findByClass(r.container, "wb-output").textContent, "中文")
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const r = mountTool("base64")
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})

/**
 * HTMLCollection 替身：只有 length + 下标访问 + 迭代器，**没有 forEach / pop**。
 * 真实浏览器里 modeRow.children 就是这个形状 —— dom-stub 把它实现成数组，
 * 才让 `children.forEach(...)` 这类写法在测试里一直绿。
 */
function htmlCollectionOf (list) {
  const collection = {
    get length () { return list.length },
    item: function (i) { return list[i] || null },
    [Symbol.iterator]: function () { return list[Symbol.iterator]() }
  }
  list.forEach(function (node, i) {
    Object.defineProperty(collection, i, { get: function () { return list[i] }, enumerable: true })
  })
  collection.forEach = undefined
  collection.pop = undefined
  return collection
}

test("模式切换：children 是 HTMLCollection（无 forEach）时不抛错且重置选中态", function () {
  const r = mountTool("base64")
  const encodeBtn = collectByAction(r.container, "mode-encode")[0]
  const modeRow = findParent(r.container, encodeBtn)
  assert.ok(modeRow && modeRow.children.length === 2, "编码/解码两个模式按钮同排")
  // 换成真实浏览器的形状：没有 forEach / pop
  const nodes = Array.prototype.slice.call(modeRow.children)
  modeRow.children = htmlCollectionOf(nodes)

  assert.doesNotThrow(function () { clickMode(r.container, "decode") },
    "真实浏览器里 children 上没有 forEach，不能让它抛 TypeError")
  assert.equal(nodes[0].className, "btn", "非选中项要被重置（line 91 的高亮不能跳过）")
  assert.equal(nodes[1].className, "btn primary", "选中项要高亮")

  // 选中态真的生效：切到 decode 后运行能解出中文
  findByClass(r.container, "wb-textarea").value = "5Lit5paH"
  collectByAction(r.container, "run")[0].fire("click", {})
  assert.equal(findByClass(r.container, "wb-output").textContent, "中文")
})

/** 找某个节点的父节点（dom-stub 不维护 parentNode） */
function findParent (root, target) {
  function walk (n) {
    for (const c of (n.children || [])) {
      if (c === target) return n
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(root)
}

function collectByAction (node, action) {
  const out = []
  function walk (n) {
    if (n.attributes && n.attributes["data-action"] === action) out.push(n)
    // 按下标遍历：有了 HTMLCollection 替身之后 children 上不再有 forEach
    const kids = n.children || []
    for (let i = 0; i < kids.length; i++) walk(kids[i])
  }
  walk(node)
  return out
}

function clickMode (node, mode) {
  const btn = collectByAction(node, "mode-" + mode)[0]
  btn.fire("click", {})
}
