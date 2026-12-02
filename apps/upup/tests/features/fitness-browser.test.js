"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")
const platform = require("../../shared/platform.js")
const dateUtil = require("../../shared/core/date.js")

function mountWith (items, opts) {
  const store = fakes.createFakeListStore(items)
  const bridge = harness.loadBrowser("shared/features/fitness")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染健身记录卡与本周汇总（class 逐字沿用源页面）", function () {
  const r = mountWith([
    { id: "f1", date: dateUtil.todayStr(), type: "cardio", name: "晨跑", durationMin: 30, calories: 200 }
  ])
  assert.equal(collectByClass(r.container, "wb-record-list").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
  assert.equal(collectByClass(r.container, "wb-muted").length, 1)
  assert.equal(collectByClass(r.container, "wb-record-preview").length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("晨跑") >= 0)
  assert.ok(texts.indexOf("本周次数") >= 0 && texts.indexOf("1") >= 0, "应渲染本周汇总")
  assert.ok(texts.indexOf("新建") >= 0)
})

test("新建按钮输入名称、时长后写 store、DOM 双变并触发 onChanged", function () {
  let changed = 0
  const r = mountWith([], { onChanged: function () { changed++ } })
  findByText(r.container, "新建").fire("click", {})
  platform.__testClickModal(true, "游泳;40")
  return Promise.resolve().then(function () {
    assert.equal(r.store.count(), 1)
    assert.equal(r.store.getAll()[0].name, "游泳")
    assert.equal(r.store.getAll()[0].durationMin, 40)
    assert.equal(collectByClass(r.container, "wb-record-card").length, 1)
    assert.equal(changed, 1)
  })
})

test("删除按钮二次确认后 store 删除，onChanged 触发", function () {
  let changed = 0
  const r = mountWith([{ id: "f1", date: dateUtil.todayStr(), type: "cardio", name: "跑", durationMin: 30 }], {
    onChanged: function () { changed++ }
  })
  findByAction(r.container, "remove").fire("click", { currentTarget: { dataset: { id: "f1" } } })
  platform.__testClickModal(true)
  return Promise.resolve().then(function () {
    assert.equal(r.store.find("f1"), null)
    assert.equal(collectByClass(r.container, "wb-record-card").length, 0)
    assert.equal(changed, 1)
  })
})

test("unmount 后容器清空，refresh 不再重绘", function () {
  const r = mountWith([{ id: "f1", date: dateUtil.todayStr(), type: "cardio", name: "跑", durationMin: 30 }])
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
