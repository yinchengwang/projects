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
  const bridge = harness.loadBrowser("shared/features/snippets")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染出通用记录卡结构（class 逐字沿用源页面）", function () {
  const r = mountWith([
    { id: "s1", title: "防抖", code: "const a = 1", language: "typescript", description: "通用防抖", tags: ["util"], favorite: true }
  ])
  assert.equal(collectByClass(r.container, "wb-record-list").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-preview").length, 1)
  assert.equal(collectByClass(r.container, "pill").length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("防抖") >= 0)
  assert.ok(texts.some(function (t) { return t.indexOf("TypeScript") >= 0 }))
  assert.ok(texts.indexOf("新建") >= 0)
})

test("点击收藏按钮：store favorite 反转，DOM 文案同步", function () {
  const r = mountWith([{ id: "s1", title: "a", code: "x", language: "go", favorite: false }])
  findByAction(r.container, "favorite").fire("click", { currentTarget: { dataset: { id: "s1" } } })
  assert.equal(r.store.find("s1").favorite, true)
  assert.equal(findByAction(r.container, "favorite").textContent, "取消收藏")
})

test("点击复制按钮：core.copy 返回代码，platform.setClipboardData 被调用、onChanged 触发", function () {
  const originalSet = platform.setClipboardData
  const originalToast = platform.showToast
  let copied = null
  platform.setClipboardData = function (opts) { copied = opts.data; return Promise.resolve() }
  platform.showToast = function () { /* 桩里静默 */ }
  let changed = 0
  const r = mountWith([{ id: "s1", title: "a", code: "copy me", language: "go" }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "copy").fire("click", { currentTarget: { dataset: { id: "s1" } } })
  return Promise.resolve().then(function () {
    platform.setClipboardData = originalSet
    platform.showToast = originalToast
    assert.equal(copied, "copy me")
    assert.equal(changed, 1)
  })
})

test("新建按钮输入标题与代码后写 store、DOM 双变；unmount 清空且不再重绘", function () {
  const r = mountWith([])
  findByText(r.container, "新建").fire("click", {})
  platform.__testClickModal(true, "新片段;const a = 1")
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
    assert.ok(collectText(r.container).indexOf("新片段") >= 0)
    r.handle.unmount()
    assert.equal(r.container.children.length, 0)
    r.handle.refresh()
    assert.equal(r.container.children.length, 0)
  })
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
