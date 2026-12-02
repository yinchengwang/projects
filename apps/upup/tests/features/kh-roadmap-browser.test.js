"use strict"
/* kh-roadmap-browser.test.js —— 项目路线浏览器层：状态流转与新增 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const PROJECTS = [
  { id: "p1", name: "手写 STL", description: "容器实现", status: "进行中", priority: "高", tags: ["cpp"], knowledgeLinks: [] },
  { id: "p2", name: "Mini-Raft", description: "一致性", status: "已完成", priority: "中", tags: ["go"], knowledgeLinks: [] }
]

function makeStore () {
  const store = fakes.createFakeListStore(PROJECTS)
  store.addProject = function (input) {
    return store.add(Object.assign({ name: "", description: "", status: "规划中", priority: "中", tags: [], knowledgeLinks: [] }, input))
  }
  store.updateProject = function (id, patch) { return store.update(id, patch) }
  return store
}

function mountWith (opts) {
  const store = makeStore()
  const bridge = harness.loadBrowser("shared/features/knowledge/roadmap")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store, knowledgeStore: fakes.createFakeListStore([]) }, opts || {}))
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

test("mount 渲染 kh-page/kh-chip/kh-list-row 与统计", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.equal(collectByClass(r.container, "kh-row-btn").length, 2)
  assert.ok(collectByClass(r.container, "kh-chip").length >= 5)
  assert.equal(collectByClass(r.container, "stat-grid").length, 1)
})

test("打开详情切换状态：store 更新、DOM 重绘、onChanged", function () {
  let changed = 0
  const r = mountWith({ onChanged: function () { changed++ } })
  collectByClass(r.container, "kh-row-btn")[0].fire("click", { currentTarget: { dataset: { id: "p1" } } })
  const done = findByText(r.container, "已完成", { key: "data-status", value: "已完成" })
  assert.ok(done)
  done.fire("click", { currentTarget: { dataset: { status: "已完成" } } })
  assert.equal(r.store.find("p1").status, "已完成")
  assert.ok(changed >= 1)
})

test("新增项目后列表增加；unmount 后 refresh 不再重绘", function () {
  const r = mountWith()
  findByText(r.container, "新增项目").fire("click", {})
  const input = collectByClass(r.container, "kh-input")[0]
  input.fire("input", { target: { value: "新项目" } })
  findByText(r.container, "保存").fire("click", {})
  assert.equal(r.store.count(), 3)
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
