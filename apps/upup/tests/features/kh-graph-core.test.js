"use strict"
/* kh-graph-core.test.js —— 知识图谱逻辑核：纯布局坐标 + 节点/边，无需 DOM */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const NODES = [
  { id: "n1", name: "指针", domain: "C/C++", level: 2 },
  { id: "n2", name: "B+ 树", domain: "数据库", level: 1 },
  { id: "n3", name: "快排", domain: "算法", level: 3 }
]
const LINKS = [{ source: "n1", target: "n2", type: "前置" }, { source: "n3", target: "n9", type: "前置" }]

function makeCore () {
  return harness.loadCore("shared/features/knowledge/graph").create({
    store: fakes.createFakeListStore(NODES),
    links: LINKS,
    layout: { width: 400, height: 300 },
    activeDomain: ""
  })
}

test("view() 返回节点列表、选中详情与关联节点（真实字段 name/domain/level）", function () {
  const core = makeCore()
  const vm = core.view()
  assert.equal(vm.list.length, 3)
  assert.equal(vm.list[0].name, "指针")
  assert.equal(vm.list[0].color, "#E5484D", "颜色来自 graph-layout.domainColor")
  assert.equal(vm.selected, null)
  core.select("n1")
  const detail = core.view()
  assert.equal(detail.selected.name, "指针")
  assert.equal(detail.related.length, 1)
  assert.equal(detail.related[0].dir, "后续")
  assert.equal(detail.related[0].name, "B+ 树")
})

test("布局坐标来自 graph-layout.js：points/edges 一对一，悬空边被过滤", function () {
  const vm = makeCore().view()
  assert.equal(vm.layout.points.length, 3)
  assert.equal(vm.layout.edges.length, 1)
  assert.equal(vm.layout.width, 400)
  const p = vm.layout.points[0]
  assert.equal(typeof p.x, "number")
  assert.equal(typeof p.y, "number")
  assert.equal(p.r, 12, "level 2 → 半径 8+2*2")
})

test("筛选域与调级写回 store，每次 view() 返回全新对象", function () {
  const core = makeCore()
  core.filter("数据库")
  const vm = core.view()
  assert.equal(vm.list.length, 1)
  assert.equal(vm.list[0].id, "n2")
  core.filter("")
  core.select("n2")
  core.adjust(1)
  assert.equal(core.view().list.filter(function (i) { return i.id === "n2" })[0].level, 2)
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.list, b.list)
  assert.notEqual(a.layout.points, b.layout.points)
})
