"use strict"
/* kh-interview-tracker-browser.test.js —— 面试追踪浏览器层：状态机与时间线 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const COMPANIES = [
  { id: "c1", name: "字节", position: "后端", status: "投递", salary: "30k", notes: "内推", timeline: [], createdAt: "2026-01-01T00:00:00.000Z" },
  { id: "c2", name: "腾讯", position: "C++", status: "offer", salary: "35k", notes: "", timeline: [], createdAt: "2026-01-05T00:00:00.000Z" }
]

function makeStore () {
  const store = fakes.createFakeListStore(COMPANIES)
  store.addCompany = function (input) {
    return store.add(Object.assign({ name: "", position: "", status: "投递", salary: "", notes: "", timeline: [] }, input))
  }
  store.updateStatus = function (id, status) { return store.update(id, { status: status }) }
  store.addInterviewRecord = function (id, record) {
    const c = store.find(id)
    return store.update(id, { timeline: (c.timeline || []).concat([record]) })
  }
  return store
}

function mountWith (opts) {
  const store = makeStore()
  const bridge = harness.loadBrowser("shared/features/knowledge/interview-tracker")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

function findByText (node, text, attr) {
  function walk (n) {
    if (n._text === text && (!attr || (n.attributes && n.attributes[attr.key] === attr.value))) return n
    for (const c of (n.children || [])) {
      const f = walk(c)
      if (f) return f
    }
    return null
  }
  return walk(node)
}

test("mount 渲染 kh-page/kh-list-row/kh-chip 与源页面按钮", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.equal(collectByClass(r.container, "kh-row-btn").length, 2)
  assert.ok(findByText(r.container, "添加公司"))
})

test("打开公司后切换状态与记录面试：store 写回、DOM 重绘、onChanged", function () {
  let changed = 0
  const r = mountWith({ onChanged: function () { changed++ } })
  collectByClass(r.container, "kh-row-btn")[0].fire("click", { currentTarget: { dataset: { id: "c1" } } })
  const one = findByText(r.container, "一面", { key: "data-status", value: "一面" })
  assert.ok(one)
  one.fire("click", { currentTarget: { dataset: { status: "一面" } } })
  assert.equal(r.store.find("c1").status, "一面")
  findByText(r.container, "记录一场").fire("click", {})
  const area = collectByClass(r.container, "kh-textarea")[0]
  area.fire("input", { target: { value: "问了智能指针" } })
  findByText(r.container, "保存记录").fire("click", {})
  assert.equal(r.store.find("c1").timeline.length, 1)
  assert.ok(r.container.textContent.indexOf("问了智能指针") >= 0)
  assert.ok(changed >= 2)
})

test("新增公司后列表增加；unmount 后 refresh 不再重绘", function () {
  const r = mountWith()
  findByText(r.container, "添加公司").fire("click", {})
  const input = collectByClass(r.container, "kh-input")[0]
  input.fire("input", { target: { value: "阿里" } })
  findByText(r.container, "保存").fire("click", {})
  assert.equal(r.store.count(), 3)
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
