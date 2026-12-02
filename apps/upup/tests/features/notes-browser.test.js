"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

function mountWith (items, opts) {
  const store = fakes.createFakeListStore(items)
  const bridge = harness.loadBrowser("shared/features/notes")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染出通用记录卡结构（class 逐字沿用源页面）", function () {
  const r = mountWith([
    { id: "n1", title: "JS 闭包", content: "闭包是函数与其词法环境的组合。", tags: ["js"], category: "frontend", pinned: true }
  ])
  const list = collectByClass(r.container, "wb-record-list")
  assert.equal(list.length, 1)
  assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-preview").length, 1)
  assert.equal(collectByClass(r.container, "pill").length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("JS 闭包") >= 0, "应渲染标题")
  assert.ok(texts.some(function (t) { return t.indexOf("前端") >= 0 }), "应渲染分类标签")
  assert.ok(texts.indexOf("新建") >= 0, "应有新建按钮")
})

test("点击置顶按钮：store 里 pinned 反转，DOM 重绘后标签文案同步", function () {
  const r = mountWith([{ id: "n1", title: "a", content: "b", tags: [], pinned: false }])
  const btn = findByAction(r.container, "pin")
  assert.ok(btn, "应有置顶按钮")
  btn.fire("click", { currentTarget: { dataset: { id: "n1" } } })
  assert.equal(r.store.find("n1").pinned, true)
  assert.equal(findByAction(r.container, "pin").textContent, "取消置顶")
})

test("新建按钮输入标题与内容后写 store、DOM 双变并触发 onChanged", function () {
  const platform = require("../../shared/platform.js")
  let changed = 0
  const r = mountWith([], { onChanged: function () { changed++ } })
  findByText(r.container, "新建").fire("click", {})
  platform.__testClickModal(true, "新标题;新内容")
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    assert.equal(r.store.getAll()[0].title, "新标题")
    assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
    assert.ok(collectText(r.container).indexOf("新标题") >= 0)
    assert.equal(changed, 1, "onChanged 应触发一次")
  })
})

test("删除按钮二次确认后 store 删除，onChanged 回调触发", function () {
  const platform = require("../../shared/platform.js")
  let changed = 0
  const r = mountWith([{ id: "n1", title: "a", content: "b", tags: [] }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "remove").fire("click", { currentTarget: { dataset: { id: "n1" } } })
  platform.__testClickModal(true)
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("n1"), null)
    assert.equal(collectByClass(r.container, "wb-record-card").length, 0)
    assert.equal(changed, 1, "onChanged 应触发一次")
  })
})

test("unmount 后容器清空，且 refresh 不再重绘", function () {
  const r = mountWith([{ id: "n1", title: "a", content: "b", tags: [] }])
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

/** 按文本精确查找节点（用于按钮文案） */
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
