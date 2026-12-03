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

test("mount 渲染标题、日期与正文容器，class 沿用源页面", function () {
  const container = global.document.createElement("div")
  const mdBlock = function (md) {
    const node = global.document.createElement("div")
    node.className = "aitimer-md"
    node.textContent = String(md || "")
    return node
  }
  const handle = harness.loadBrowser("shared/features/aitimer/doc").mount(container, {
    doc: { id: "d1", title: "每日简报", date: "2026-12-01", body: "正文", size: 2048 },
    mdBlock: mdBlock
  })
  assert.equal(collectByClass(container, "aitimer-page").length, 1)
  assert.equal(collectByClass(container, "aitimer-md").length, 1)
  assert.match(container.textContent, /每日简报/)
  assert.match(container.textContent, /2026-12-01/)
  assert.ok(handle.core.view().bodyHtml)
})

test("前后篇链接由 core 导航数据生成，unmount 清空", function () {
  const container = global.document.createElement("div")
  const index = {
    collections: [{ id: "briefing", name: "简报", docs: [
      { id: "a", title: "A" }, { id: "b", title: "B" }, { id: "c", title: "C" }
    ] }]
  }
  const handle = harness.loadBrowser("shared/features/aitimer/doc").mount(container, {
    doc: { id: "b", title: "B", body: "正文" }, index: index,
    mdBlock: function () { return global.document.createElement("div") }
  })
  const links = collectByClass(container, "aitimer-nav-link")
  const texts = links.map(function (n) { return n.textContent })
  assert.ok(texts.some(function (t) { return t.indexOf("上一篇") >= 0 }))
  assert.ok(texts.some(function (t) { return t.indexOf("下一篇") >= 0 }))
  handle.unmount()
  assert.equal(container.children.length, 0)
})

test("只注入 api 时 mount 按 docId 异步拉正文，兑现后显示真实标题/正文", async function () {
  const container = global.document.createElement("div")
  const doc = { id: "d2", title: "异步加载的真实文档", date: "2026-12-03", body: "真实正文内容", size: 4096 }
  const api = { getDoc: function (id) {
    assert.equal(id, "d2")
    return Promise.resolve({ doc: doc })
  } }
  const mdBlock = function (md) {
    const node = global.document.createElement("div")
    node.className = "aitimer-md"
    node.textContent = String(md || "")
    return node
  }
  const handle = harness.loadBrowser("shared/features/aitimer/doc").mount(container, {
    docId: "d2", api: api, mdBlock: mdBlock
  })
  assert.equal(handle.core.view().title, "")
  await new Promise(function (resolve) { setTimeout(resolve, 0) })
  assert.equal(handle.core.view().title, "异步加载的真实文档")
  assert.match(container.textContent, /异步加载的真实文档/)
  assert.match(container.textContent, /真实正文内容/)
  assert.doesNotMatch(container.textContent, /文档不存在/)
})

test("返回句柄带 load，可再次拉数据并重绘", async function () {
  const container = global.document.createElement("div")
  const api = { getDoc: function (id) { return Promise.resolve({ doc: { id: id, title: "再次加载", body: "新正文" } }) } }
  const handle = harness.loadBrowser("shared/features/aitimer/doc").mount(container, {
    api: api, mdBlock: function () { return global.document.createElement("div") }
  })
  assert.equal(typeof handle.load, "function")
  const vm = await handle.load("d3")
  assert.equal(vm.title, "再次加载")
  assert.match(container.textContent, /再次加载/)
})

test("getDoc 失败：写 vm.error 并渲染读取失败提示（不再未处理拒绝）", async function () {
  const container = global.document.createElement("div")
  const api = { getDoc: function () { return Promise.reject(new Error("磁盘读不到")) } }
  const handle = harness.loadBrowser("shared/features/aitimer/doc").mount(container, {
    api: api, docId: "d9", mdBlock: function () { return global.document.createElement("div") }
  })
  const vm = await handle.load("d9")
  assert.equal(vm.error, "磁盘读不到")
  assert.ok(container.textContent.indexOf("读取失败") >= 0, "页面要有错误提示")
  assert.ok(container.textContent.indexOf("磁盘读不到") >= 0, "提示要带具体原因")
})
