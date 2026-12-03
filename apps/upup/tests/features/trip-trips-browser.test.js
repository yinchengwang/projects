"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

function fakeStore () {
  return {
    rows: [{ id: "t1", title: "杭州", date: "2026-10-01", location: "西湖" }],
    listSync: function () { return this.rows },
    removed: [],
    remove: function (id) { this.removed.push(id); this.rows = [] }
  }
}

test("mount 渲染 trip-page 与 trip-row，class 沿用源页面", function () {
  const container = global.document.createElement("div")
  const handle = harness.loadBrowser("shared/features/trip/trips")
    .mount(container, { store: fakeStore() })
  assert.equal(collectByClass(container, "trip-page").length, 1)
  const rows = collectByClass(container, "trip-row")
  assert.equal(rows.length, 1)
  assert.equal(collectByClass(container, "trip-row-title")[0].textContent, "杭州")
  assert.ok(handle.core.view().groups)
})

test("删除按钮走 core.remove，refresh 后行消失；unmount 清空容器", function () {
  const container = global.document.createElement("div")
  const store = fakeStore()
  const handle = harness.loadBrowser("shared/features/trip/trips").mount(container, { store: store })
  const btn = collectByClass(container, "trip-row-del")[0]
  assert.ok(btn, "应有删除按钮")
  btn.fire("click")
  assert.deepEqual(store.removed, ["t1"])
  assert.equal(collectByClass(container, "trip-row").length, 0)
  handle.unmount()
  assert.equal(container.children.length, 0)
})
