"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")
const platform = require("../../shared/platform.js")

function mountWith (items, opts) {
  const store = fakes.createFakeListStore(items)
  const bridge = harness.loadBrowser("shared/features/insights")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染闪念专用卡与快速输入（class 逐字沿用源页面）", function () {
  const r = mountWith([
    { id: "i1", content: "一个想法", tags: ["arch"], pinned: true, archived: false }
  ])
  assert.equal(collectByClass(r.container, "wb-quick-add").length, 1)
  assert.equal(collectByClass(r.container, "wb-insight-list").length, 1)
  assert.equal(collectByClass(r.container, "wb-insight-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-insight-content").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 1)
  assert.equal(collectByClass(r.container, "pill").length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("一个想法") >= 0)
  assert.ok(texts.some(function (t) { return t.indexOf("置顶") >= 0 }))
  assert.ok(texts.indexOf("记下") >= 0)
})

test("快速输入后点记下按钮：store 写入、DOM 双变并触发 onChanged", function () {
  let changed = 0
  const r = mountWith([], { onChanged: function () { changed++ } })
  const input = findByClass(r.container, "wb-input")
  input.value = "  新闪念  "
  findByText(r.container, "记下").fire("click", {})
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    assert.equal(r.store.getAll()[0].content, "新闪念")
    assert.equal(collectByClass(r.container, "wb-insight-card").length, 1)
    assert.equal(changed, 1)
  })
})

test("点击置顶按钮：store.pinned 反转，DOM 文案同步", function () {
  const r = mountWith([{ id: "i1", content: "a", tags: [], pinned: false, archived: false }])
  findByAction(r.container, "togglePin").fire("click", { currentTarget: { dataset: { id: "i1" } } })
  assert.equal(r.store.find("i1").pinned, true)
  assert.equal(findByAction(r.container, "togglePin").textContent, "取消置顶")
})

test("删除按钮二次确认后 store 删除，onChanged 触发", function () {
  let changed = 0
  const r = mountWith([{ id: "i1", content: "a", tags: [], pinned: false, archived: false }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "remove").fire("click", { currentTarget: { dataset: { id: "i1" } } })
  platform.__testClickModal(true)
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("i1"), null)
    assert.equal(collectByClass(r.container, "wb-insight-card").length, 0)
    assert.equal(changed, 1)
  })
})

test("unmount 后容器清空，refresh 不再重绘", function () {
  const r = mountWith([{ id: "i1", content: "a", tags: [], pinned: false, archived: false }])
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

/** 按精确 class token 深度收集节点 */
function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

/** 深度查找第一个精确 class token 匹配的节点 */
function findByClass (node, cls) {
  const list = collectByClass(node, cls)
  return list.length ? list[0] : null
}

/** 按 data-action 精确查找节点 */
function findByAction (node, action) {
  function walk (n) {
    if (n.attributes && n.attributes["data-action"] === action) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

/** 按文本精确查找节点 */
function findByText (node, text) {
  function walk (n) {
    if (n._text === text) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}
