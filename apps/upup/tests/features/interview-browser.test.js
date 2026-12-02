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
  const bridge = harness.loadBrowser("shared/features/interview")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染出通用记录卡结构（class 逐字沿用源页面）", function () {
  const r = mountWith([
    { id: "q1", question: "虚拟 DOM？", answer: "对象树", category: "frontend", difficulty: "hard", starred: true, reviewCount: 2 }
  ])
  assert.equal(collectByClass(r.container, "wb-record-list").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("虚拟 DOM？") >= 0)
  assert.ok(texts.some(function (t) { return t.indexOf("困难") >= 0 }))
  assert.ok(texts.indexOf("新建") >= 0)
})

test("点击收藏按钮：store starred 反转，DOM 文案同步", function () {
  const r = mountWith([{ id: "q1", question: "q", answer: "a", category: "other", difficulty: "med", starred: false }])
  findByAction(r.container, "favorite").fire("click", { currentTarget: { dataset: { id: "q1" } } })
  assert.equal(r.store.find("q1").starred, true)
  assert.equal(findByAction(r.container, "favorite").textContent, "取消收藏")
})

test("点击复习按钮：reviewCount +1，DOM 显示新次数并触发 onChanged", function () {
  let changed = 0
  const r = mountWith([{ id: "q1", question: "q", answer: "a", category: "other", difficulty: "med", reviewCount: 1 }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "review").fire("click", { currentTarget: { dataset: { id: "q1" } } })
  assert.equal(r.store.find("q1").reviewCount, 2)
  assert.ok(collectText(r.container).some(function (t) { return t.indexOf("复习 2 次") >= 0 }))
  assert.equal(changed, 1)
})

test("新建按钮写入 store、删除按钮二次确认后删除；unmount 清空容器", function () {
  const r = mountWith([])
  findByText(r.container, "新建").fire("click", {})
  platform.__testClickModal(true, "新题？;答案")
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    const id = r.store.getAll()[0].id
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
