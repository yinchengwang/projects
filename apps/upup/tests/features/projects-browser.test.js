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
  const bridge = harness.loadBrowser("shared/features/projects")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染专用项目卡（wb-project-card/open/list，逐字沿用源页面）", function () {
  const r = mountWith([
    { id: "p1", name: "DevBench", description: "工作台", techStack: ["JS", "Node"], status: "active", stars: 5, progress: 25 }
  ])
  assert.equal(collectByClass(r.container, "wb-project-list").length, 1)
  assert.equal(collectByClass(r.container, "wb-project-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-project-open").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 2)
  assert.equal(collectByClass(r.container, "pill").length, 2)
  assert.equal(collectByClass(r.container, "progress").length, 1)
  assert.equal(collectByClass(r.container, "progress-label")[0].textContent, "25%")
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("DevBench · 进行中") >= 0)
  assert.ok(texts.some(function (t) { return t.indexOf("工作台") >= 0 }))
  assert.ok(texts.indexOf("新建项目") >= 0)
})

test("点击进度按钮：输入百分比后 store 与 DOM 双变并触发 onChanged", function () {
  let changed = 0
  const r = mountWith([{ id: "p1", name: "P", status: "active", progress: 0 }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "progress").fire("click", { currentTarget: { dataset: { id: "p1" } } })
  platform.__testClickModal(true, "60")
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("p1").progress, 60)
    assert.equal(collectByClass(r.container, "progress-label")[0].textContent, "60%")
    assert.equal(changed, 1)
  })
})

test("新建项目按钮输入名称后写 store、DOM 双变；unmount 清空且不再重绘", function () {
  const r = mountWith([])
  findByText(r.container, "新建项目").fire("click", {})
  platform.__testClickModal(true, "新项目")
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    assert.equal(collectByClass(r.container, "wb-project-card").length, 1)
    r.handle.unmount()
    assert.equal(r.container.children.length, 0)
    r.handle.refresh()
    assert.equal(r.container.children.length, 0)
  })
})

test("删除按钮二次确认后 store 删除，onChanged 触发", function () {
  let changed = 0
  const r = mountWith([{ id: "p1", name: "P", status: "active" }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "remove").fire("click", { currentTarget: { dataset: { id: "p1" } } })
  platform.__testClickModal(true)
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("p1"), null)
    assert.equal(collectByClass(r.container, "wb-project-card").length, 0)
    assert.equal(changed, 1)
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
