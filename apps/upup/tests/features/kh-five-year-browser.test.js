"use strict"
/* kh-five-year-browser.test.js —— 五年计划浏览器层：月历网格 / 打卡 / 日编辑 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const seedData = require("../../shared/knowledge/seed-data.js")

function makeStore () {
  const data = {}
  function ensure (y, m, d) {
    data[y] = data[y] || {}
    data[y][m] = data[y][m] || {}
    data[y][m][d] = data[y][m][d] || { checks: {}, note: "", hasLearning: false }
    return data[y][m][d]
  }
  return {
    data: data,
    getDay: function (y, m, d) { return data[y] && data[y][m] ? data[y][m][d] || null : null },
    setDay: function (y, m, d, payload) {
      const cur = ensure(y, m, d)
      data[y][m][d] = Object.assign({}, cur, payload, { checks: Object.assign({}, cur.checks, payload.checks) })
      return data
    },
    deleteDay: function (y, m, d) { if (data[y] && data[y][m]) delete data[y][m][d]; return data },
    toggleCheck: function (y, m, d, habit) {
      const cur = ensure(y, m, d); cur.checks = cur.checks || {}; cur.checks[habit] = !cur.checks[habit]; return data
    },
    toggleLearning: function (y, m, d) { const cur = ensure(y, m, d); cur.hasLearning = !cur.hasLearning; return data },
    getStreak: function () { return 3 },
    getTotalDays: function () { return 12 },
    getMonthPct: function () { return 40 }
  }
}

function mountWith (opts) {
  const store = makeStore()
  const bridge = harness.loadBrowser("shared/features/knowledge/five-year")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({
    store: store, seedData: seedData, year: 2026, month: 2, today: "2026-02-15"
  }, opts || {}))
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

function findByText (node, text) {
  function walk (n) {
    if (n._text === text) return n
    for (const c of (n.children || [])) {
      const f = walk(c)
      if (f) return f
    }
    return null
  }
  return walk(node)
}

test("mount 渲染 kh-page / kh-week-head / kh-week-row / kh-day-cell / kh-chip", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.equal(collectByClass(r.container, "kh-week-head").length, 1)
  assert.equal(collectByClass(r.container, "kh-week-row").length, 4)
  assert.equal(collectByClass(r.container, "kh-day-cell").length, 28 + 0)
  assert.ok(collectByClass(r.container, "kh-chip").length >= 4)
})

test("快速打卡写回 store 并触发 onChanged，年份切换更新标题", function () {
  let changed = 0
  const r = mountWith({ onChanged: function () { changed++ } })
  const habit = collectByClass(r.container, "kh-chip")[0]
  habit.fire("click", { currentTarget: { dataset: { habit: "h-algo" } } })
  assert.equal(r.store.getDay(2026, 2, 15).checks["h-algo"], true)
  assert.ok(changed >= 1)
  findByText(r.container, "下一年").fire("click", { currentTarget: { dataset: { delta: "1" } } })
  assert.equal(r.handle.core.view().year, 2027)
})

test("打开某天、保存笔记后 store 更新；unmount 后 refresh 不再重绘", function () {
  const r = mountWith()
  const cells = collectByClass(r.container, "kh-day-cell").filter(function (n) { return n._text === "20" })
  cells[0].fire("click", { currentTarget: { dataset: { day: "20" } } })
  assert.equal(r.handle.core.view().showEdit, true)
  const area = collectByClass(r.container, "kh-textarea")[0]
  area.value = "学了图算法"
  area.fire("input", { target: { value: "学了图算法" } })
  findByText(r.container, "保存").fire("click", {})
  assert.equal(r.store.getDay(2026, 2, 20).note, "学了图算法")
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
