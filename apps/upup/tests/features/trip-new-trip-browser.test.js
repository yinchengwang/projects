"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()
const harness = require("./helpers/feature-harness.js")
const platform = require("../../shared/platform.js")

function collectByClass (node, cls, out) {
  const found = out || []
  const tokens = String(node.className || "").split(/\s+/)
  if (tokens.indexOf(cls) >= 0) found.push(node)
  ;(node.children || []).forEach(function (child) { collectByClass(child, cls, found) })
  return found
}

function fakeStore () {
  return {
    added: [],
    add: function (p) { this.added.push(p); return Promise.resolve(Object.assign({ id: "t1" }, p)) }
  }
}

test("mount 渲染表单字段，输入后保存走 store.add 并回调 onChanged", async function () {
  const store = fakeStore()
  const container = global.document.createElement("div")
  let changed = 0
  const handle = harness.loadBrowser("shared/features/trip/new-trip").mount(container, {
    store: store, onChanged: function () { changed++ }
  })
  assert.equal(collectByClass(container, "trip-field").length, 7, "标题/日期/地点/天气/同行/标签/备注共 7 个字段")
  const inputs = collectByClass(container, "trip-input")
  const set = function (name, value) {
    const input = inputs.filter(function (n) { return n.getAttribute("data-field") === name })[0]
    input.fire("input", { target: { value: value } })
  }
  set("title", "杭州")
  set("date", "2026-11-20")
  set("tagsText", "出差,亲子")
  const save = collectByClass(container, "trip-btn").filter(function (n) { return n.textContent === "保存" })[0]
  save.fire("click")
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.equal(store.added.length, 1)
  assert.equal(store.added[0].title, "杭州")
  assert.deepEqual(store.added[0].tags, ["出差", "亲子"])
  assert.equal(changed, 0, "onChanged 只在数据变更后回调（保存成功经 onSaved 通知）")
  assert.ok(handle.core)
})

test("保存失败时提示错误且 saving 复位", async function () {
  const store = {
    add: function () { return Promise.reject(new Error("写库失败")) }
  }
  const container = global.document.createElement("div")
  const toasts = []
  const original = platform.showToast
  platform.showToast = function (o) { toasts.push(o.title); return null }
  try {
    harness.loadBrowser("shared/features/trip/new-trip").mount(container, { store: store })
    const inputs = collectByClass(container, "trip-input")
    inputs[0].fire("input", { target: { value: "杭州" } })
    inputs[1].fire("input", { target: { value: "2026-11-20" } })
    collectByClass(container, "trip-btn").filter(function (n) { return n.textContent === "保存" })[0].fire("click")
    await new Promise(function (r) { setTimeout(r, 0) })
    assert.ok(toasts.some(function (t) { return t.indexOf("写库失败") >= 0 }))
    const save = collectByClass(container, "trip-btn").filter(function (n) { return n.textContent === "保存" })[0]
    assert.ok(save, "保存失败后按钮文案应复位")
  } finally {
    platform.showToast = original
  }
})

test("unmount 清空容器", function () {
  const container = global.document.createElement("div")
  const handle = harness.loadBrowser("shared/features/trip/new-trip").mount(container, { store: fakeStore() })
  handle.unmount()
  assert.equal(container.children.length, 0)
})
