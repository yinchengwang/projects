"use strict"
/* kh-radar-core.test.js —— 技术雷达逻辑核：seed-data + radar-layout 纯坐标 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const seedData = require("../../shared/knowledge/seed-data.js")
const radarLayout = require("../../shared/knowledge/radar-layout.js")

function makeCore (opts) {
  const quizStore = {
    getProgress: function () { return { total: 4, answered: 2 } }
  }
  const knowledgeStore = {
    getGaps: function () {
      return {
        "算法": { level: 40, target: 80 },
        "数据库": { level: 70, target: 65 }
      }
    }
  }
  return harness.loadCore("shared/features/knowledge/radar").create(Object.assign({
    seedData: seedData, quizStore: quizStore, knowledgeStore: knowledgeStore,
    radarModule: radarLayout, box: { width: 400, height: 400 }
  }, opts || {}))
}

test("view() 产出知识点/技术栈/差距三套数据与真实字段", function () {
  const vm = makeCore().view()
  assert.equal(vm.mode, "quadrant")
  assert.equal(vm.items.length, seedData.RADAR_ITEMS.length)
  assert.equal(vm.items[0].recommend, 1)
  assert.equal(vm.rows.length, 7)
  assert.equal(vm.rows[0].percent, 50)
  assert.equal(vm.gaps.length, 2)
  assert.equal(vm.gaps[0].key, "算法", "差距大的排前")
  assert.equal(vm.gaps[0].advice, "建议优先安排专项练习")
  assert.equal(vm.gaps[1].gap, 0)
  assert.equal(vm.stats.items, 18)
})

test("layout 坐标来自 radar-layout：quadrant 气泡与 stack 多边形", function () {
  const vm = makeCore().view()
  assert.equal(vm.layout.points.length, 18)
  assert.equal(typeof vm.layout.points[0].x, "number")
  assert.equal(typeof vm.layout.points[0].y, "number")
  assert.ok(vm.layout.cx === 200 && vm.layout.cy === 200)
  const stack = makeCore({ mode: "stack" }).view()
  assert.equal(stack.layout.points.length, 7)
  assert.equal(stack.layout.axes.length, 7)
})

test("象限筛选与模式切换同步 list，view() 每次返回全新对象", function () {
  const core = makeCore()
  core.pickQuadrant("language")
  const vm = core.view()
  assert.ok(vm.list.length > 0)
  assert.ok(vm.list.every(function (i) { return i.quadrant === "language" }))
  core.mode("gap")
  assert.equal(core.view().mode, "gap")
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.layout.points, b.layout.points)
})
