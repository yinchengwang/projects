"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")

function fakeMood () {
  const rows = []
  return {
    rows: rows,
    getAll: function () { return rows.slice() },
    getByDate: function (date) { return rows.find(function (r) { return r.date === date }) || null },
    upsertToday: function (payload) {
      const today = require("../../shared/core/date.js").todayStr()
      const found = rows.find(function (r) { return r.date === today })
      if (found) Object.assign(found, payload)
      else rows.push(Object.assign({ date: today }, payload))
    }
  }
}

test("mount 渲染 5 个心情按钮", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/mood")
  bridge.mount(container, { store: fakeMood() })
  const buttons = findByClass(container, "wb-mood")
  assert.ok(buttons, "应渲染心情按钮")
  assert.equal(collectByClass(container, "wb-mood").length, 5)
})

test("点击某级后该级 active 且记录进 store", function () {
  const store = fakeMood()
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/mood")
  bridge.mount(container, { store: store })
  const btn = collectByClass(container, "wb-mood")[2]
  btn.fire("click", { currentTarget: { dataset: { level: "3" } } })
  assert.equal(store.rows[0].level, 3)
  const active = collectByClass(container, "wb-mood").filter(function (b) {
    return b.className.indexOf("is-active") >= 0
  })
  assert.equal(active.length, 1)
})

test("unmount 后容器清空", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/mood")
  const handle = bridge.mount(container, { store: fakeMood() })
  handle.unmount()
  assert.equal(container.children.length, 0)
})

/** 深度收集 className 含给定 class token 的节点 */
function collectByClass (node, cls) {
  const out = []
  ;(function walk (n) {
    const tokens = String(n.className || "").split(/\s+/)
    if (tokens.indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  })(node)
  return out
}

function findByClass (node, cls) {
  const list = collectByClass(node, cls)
  return list.length ? list[0] : null
}

test("set 后调用 onChanged 并传入新视图模型", function () {
  const store = fakeMood()
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/mood")
  let called = 0
  let received = null
  const handle = bridge.mount(container, {
    store: store,
    onChanged: function (vm) { called += 1; received = vm }
  })
  const btn = collectByClass(container, "wb-mood")[2]
  btn.fire("click", { currentTarget: { dataset: { level: "3" } } })
  assert.equal(called, 1, "onChanged 应调用一次")
  assert.ok(received && received.current === 3, "回调参数应是新视图模型且 current=3")
})
