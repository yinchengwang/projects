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
    removed: [],
    get: function (id) {
      return Promise.resolve({ id: id, title: "成都", date: "2026-11-01", location: "宽窄巷子", tags: ["旅行"] })
    },
    getPhotoUrls: function () { return Promise.resolve([{ photoId: "p1", url: "blob:fake" }]) },
    update: function (id, patch) { return Promise.resolve(Object.assign({ id: id, title: "成都", date: "2026-11-01", tags: [] }, patch)) },
    remove: function (id) { this.removed.push(id); return Promise.resolve(true) }
  }
}

test("mount(id) 异步加载记录与照片，渲染标题与 trip-photo-img", async function () {
  const container = global.document.createElement("div")
  const handle = harness.loadBrowser("shared/features/trip/trip-detail").mount(container, {
    store: fakeStore(), recordId: "t1"
  })
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.match(container.textContent, /成都/)
  assert.equal(collectByClass(container, "trip-photo-img").length, 1)
  assert.ok(handle.core.view().trip)
})

test("删除按钮经确认后调 store.remove", async function () {
  const store = fakeStore()
  const container = global.document.createElement("div")
  const original = platform.showModal
  platform.showModal = function () { return Promise.resolve({ confirm: true }) }
  try {
    const handle = harness.loadBrowser("shared/features/trip/trip-detail").mount(container, {
      store: store, recordId: "t1"
    })
    await new Promise(function (r) { setTimeout(r, 0) })
    const del = collectByClass(container, "trip-btn").filter(function (n) { return n.textContent === "删除" })[0]
    del.fire("click")
    await new Promise(function (r) { setTimeout(r, 0) })
    assert.deepEqual(store.removed, ["t1"])
    handle.unmount()
  } finally {
    platform.showModal = original
  }
})

test("记录不存在时渲染空态", async function () {
  const container = global.document.createElement("div")
  harness.loadBrowser("shared/features/trip/trip-detail").mount(container, {
    store: { get: function () { return Promise.resolve(null) }, getPhotoUrls: function () { return Promise.resolve([]) } },
    recordId: "nope"
  })
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.match(container.textContent, /记录不存在/)
})

test("读记录失败时渲染「读取失败」而不是「记录不存在」", async function () {
  const container = global.document.createElement("div")
  const handle = harness.loadBrowser("shared/features/trip/trip-detail").mount(container, {
    store: {
      get: function () { return Promise.reject(new Error("存储挂了")) },
      getPhotoUrls: function () { return Promise.resolve([]) }
    },
    recordId: "t1"
  })
  await new Promise(function (r) { setTimeout(r, 0) })
  assert.ok(container.textContent.indexOf("读取失败") >= 0)
  assert.ok(container.textContent.indexOf("存储挂了") >= 0)
  handle.unmount()
})
