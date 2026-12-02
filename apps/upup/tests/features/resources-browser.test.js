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
  const bridge = harness.loadBrowser("shared/features/resources")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染出通用记录卡结构（class 逐字沿用源页面）", function () {
  const r = mountWith([
    { id: "r1", title: "MDN", url: "https://developer.mozilla.org", type: "doc", category: "frontend", stars: 5, note: "文档" }
  ])
  assert.equal(collectByClass(r.container, "wb-record-list").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-preview").length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("MDN") >= 0)
  assert.ok(texts.some(function (t) { return t.indexOf("文档") >= 0 }))
  assert.ok(texts.indexOf("新建") >= 0)
})

test("点击打开按钮：core.open 返回 url，browser 层调用 openUrl 并触发 onChanged", function () {
  const opened = []
  let changed = 0
  const r = mountWith([{ id: "r1", title: "a", url: "https://example.com", type: "article", stars: 3 }], {
    openUrl: function (url) { opened.push(url) },
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "open").fire("click", { currentTarget: { dataset: { id: "r1" } } })
  assert.deepEqual(opened, ["https://example.com"])
  assert.equal(changed, 1)
})

test("无链接的资源点击打开：不调用 openUrl", function () {
  const opened = []
  const originalToast = platform.showToast
  platform.showToast = function () { /* 桩里静默 */ }
  const r = mountWith([{ id: "r2", title: "b", type: "book", stars: 3 }], {
    openUrl: function (url) { opened.push(url) }
  })
  findByAction(r.container, "open").fire("click", { currentTarget: { dataset: { id: "r2" } } })
  platform.showToast = originalToast
  assert.equal(opened.length, 0)
})

test("新建写入 store、归档切换、删除后 DOM 双变；unmount 清空且不再重绘", function () {
  const r = mountWith([])
  findByText(r.container, "新建").fire("click", {})
  platform.__testClickModal(true, "新资源;https://x")
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    const id = r.store.getAll()[0].id
    findByAction(r.container, "archive").fire("click", { currentTarget: { dataset: { id: id } } })
    assert.equal(r.store.find(id).archived, true)
    findByAction(r.container, "remove").fire("click", { currentTarget: { dataset: { id: id } } })
    platform.__testClickModal(true)
    return Promise.resolve()
  }).then(function () {
    assert.equal(r.store.count(), 0)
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
