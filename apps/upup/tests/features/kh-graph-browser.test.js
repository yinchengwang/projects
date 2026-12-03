"use strict"
/* kh-graph-browser.test.js —— 知识图谱浏览器层：注入 createGraph 工厂，不测像素 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")
const graphLayout = require("../../shared/knowledge/graph-layout.js")

const NODES = [
  { id: "n1", name: "指针", domain: "C/C++", level: 2 },
  { id: "n2", name: "B+ 树", domain: "数据库", level: 1 }
]
const LINKS = [{ source: "n1", target: "n2", type: "前置" }]

function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

function fakeFactory () {
  const calls = []
  const instance = { attachCanvas: function () { calls.push("attach") }, destroy: function () { calls.push("destroy") } }
  function createGraph (config) { calls.push({ config: config }); return instance }
  return { createGraph: createGraph, calls: calls, instance: instance }
}

function mountWith (opts) {
  const factory = fakeFactory()
  const bridge = harness.loadBrowser("shared/features/knowledge/graph")
  dom.install()
  const container = global.document.createElement("div")
  const store = fakes.createFakeListStore(NODES)
  const handle = bridge.mount(container, Object.assign({
    store: store, links: LINKS, layout: { width: 400, height: 300 }, createGraph: factory.createGraph
  }, opts || {}))
  return { handle: handle, container: container, store: store, factory: factory }
}

test("mount 渲染源页面结构，并把坐标交给注入的 createGraph 工厂", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.equal(collectByClass(r.container, "kh-canvas").length, 1)
  assert.equal(collectByClass(r.container, "kh-canvas-wrap").length, 1)
  assert.equal(collectByClass(r.container, "kh-list-row").length, 2)
  const creates = r.factory.calls.filter(function (c) { return c && c.config })
  assert.equal(creates.length, 1)
  assert.equal(creates[0].config.nodes.length, 2)
  assert.equal(creates[0].config.links.length, 1)
  assert.equal(typeof creates[0].config.points[0].x, "number")
})

test("注入组件的 nodes/links 用原始 {source,target} 形状，真实布局仍能画出边", function () {
  const r = mountWith()
  const config = r.factory.calls.filter(function (c) { return c && c.config })[0].config
  assert.deepEqual(Object.keys(config.links[0]).sort(), ["source", "target", "type"])
  assert.equal(config.links[0].source, "n1")
  assert.equal(config.links[0].target, "n2")
  assert.equal(config.nodes[0].name, "指针", "节点为原始结构，非布局点位")
  // 真实 knowledge-graph.js 会拿 config.nodes/config.links 再跑一次 graph-layout.layout()
  const geo = graphLayout.layout(config.nodes, config.links, { width: 400, height: 300 })
  assert.ok(geo.edges.length > 0, "真实组件重算布局后边不应丢失")
  assert.equal(geo.edges[0].from, "n1")
  assert.equal(geo.edges[0].to, "n2")
})

test("点击节点后详情区出现，掌握度按钮写回 store 并触发 onChanged", function () {
  let changed = 0
  const r = mountWith({ onChanged: function () { changed++ } })
  const rows = collectByClass(r.container, "kh-row-btn")
  rows[0].fire("click", { currentTarget: { dataset: { id: "n1" } } })
  assert.equal(r.handle.core.view().selectedId, "n1")
  assert.ok(r.container.textContent.indexOf("C/C++") >= 0)
  const plus = r.container.children[0].children.filter(function (n) { return n._text === "掌握度 +1" })[0]
  const deltaBtn = (function find (n) {
    if (n._text === "掌握度 +1") return n
    for (const c of (n.children || [])) {
      const f = find(c)
      if (f) return f
    }
    return null
  })(r.container)
  assert.ok(deltaBtn || plus, "应有掌握度 +1 按钮")
  ;(deltaBtn || plus).fire("click", { currentTarget: { dataset: { delta: "1" } } })
  assert.equal(r.store.find("n1").level, 3)
  assert.ok(changed >= 1)
})

test("unmount 调用 factory.destroy，容器清空后 refresh 不再重绘", function () {
  const r = mountWith()
  r.handle.unmount()
  assert.ok(r.factory.calls.some(function (c) { return c === "destroy" }))
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})

test("attachCanvas 时画布已在容器内（否则量不到尺寸，永久空白）", function () {
  const seen = []
  const bridge = harness.loadBrowser("shared/features/knowledge/graph")
  dom.install()
  const container = global.document.createElement("div")
  const store = fakes.createFakeListStore(NODES)
  const handle = bridge.mount(container, {
    store: store, links: LINKS, layout: { width: 400, height: 300 },
    createGraph: function () {
      return {
        attachCanvas: function (canvas) { seen.push(inContainer(container, canvas)) },
        destroy: function () {}
      }
    }
  })
  assert.deepEqual(seen, [true], "attachCanvas 必须在 appendChild 之后调用")
  handle.unmount()
})

/** 目标节点是否在容器子树里（dom-stub 不维护 parentNode，只能自己走一遍） */
function inContainer (root, target) {
  if (root === target) return true
  for (const c of (root.children || [])) {
    if (inContainer(c, target)) return true
  }
  return false
}
