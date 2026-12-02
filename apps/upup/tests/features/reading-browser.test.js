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
  const bridge = harness.loadBrowser("shared/features/reading")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染读书记录卡与进度条（class 逐字沿用源页面与公共构件）", function () {
  const r = mountWith([
    { id: "b1", title: "代码整洁之道", author: "Martin", totalPages: 200, currentPage: 50, status: "reading", rating: 5 }
  ])
  assert.equal(collectByClass(r.container, "wb-record-list").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-preview").length, 1)
  assert.equal(collectByClass(r.container, "progress").length, 1)
  assert.equal(collectByClass(r.container, "progress-label")[0].textContent, "25%")
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("代码整洁之道") >= 0)
  assert.ok(texts.some(function (t) { return t.indexOf("50 / 200 页") >= 0 }))
  assert.ok(texts.indexOf("新建") >= 0)
})

test("点击进度按钮：输入页码后 store 与 DOM 双变并触发 onChanged", function () {
  let changed = 0
  const r = mountWith([
    { id: "b1", title: "书", totalPages: 100, currentPage: 10, status: "reading" }
  ], { onChanged: function () { changed++ } })
  findByAction(r.container, "progress").fire("click", { currentTarget: { dataset: { id: "b1" } } })
  platform.__testClickModal(true, "50")
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("b1").currentPage, 50)
    assert.equal(collectByClass(r.container, "progress-label")[0].textContent, "50%")
    assert.equal(changed, 1)
  })
})

test("新建按钮输入书名与页数后写 store、DOM 双变；读满自动已读", function () {
  const r = mountWith([])
  findByText(r.container, "新建").fire("click", {})
  platform.__testClickModal(true, "新书;100;100")
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    assert.equal(r.store.getAll()[0].status, "finished")
    assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
    assert.ok(collectText(r.container).indexOf("新书") >= 0)
  })
})

test("删除按钮二次确认后 store 删除，onChanged 回调触发", function () {
  let changed = 0
  const r = mountWith([{ id: "b1", title: "书", totalPages: 100, currentPage: 10, status: "reading" }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "remove").fire("click", { currentTarget: { dataset: { id: "b1" } } })
  platform.__testClickModal(true)
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("b1"), null)
    assert.equal(collectByClass(r.container, "wb-record-card").length, 0)
    assert.equal(changed, 1)
  })
})

test("unmount 后容器清空，refresh 不再重绘", function () {
  const r = mountWith([{ id: "b1", title: "书", totalPages: 100, currentPage: 10, status: "reading" }])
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
