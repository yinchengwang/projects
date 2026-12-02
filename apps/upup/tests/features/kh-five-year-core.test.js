"use strict"
/* kh-five-year-core.test.js —— 五年计划逻辑核：自定义对象域 fiveYearPlan + 月历 */
const test = require("node:test")
const assert = require("node:assert/strict")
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
      const cur = ensure(y, m, d)
      cur.checks = cur.checks || {}
      cur.checks[habit] = !cur.checks[habit]
      return data
    },
    toggleLearning: function (y, m, d) { const cur = ensure(y, m, d); cur.hasLearning = !cur.hasLearning; return data },
    getStreak: function () { return 3 },
    getTotalDays: function () { return 12 },
    getMonthPct: function () { return 40 }
  }
}

function makeCore (store) {
  return harness.loadCore("shared/features/knowledge/five-year").create({
    store: store || makeStore(), seedData: seedData, year: 2026, month: 2, today: "2026-02-15"
  })
}

test("view() 生成 2 月月历网格，空位补齐、打卡/学习标记来自 store", function () {
  const store = makeStore()
  store.toggleCheck(2026, 2, 15, "h-algo")
  store.toggleLearning(2026, 2, 15)
  const vm = makeCore(store).view()
  assert.equal(vm.year, 2026)
  assert.equal(vm.month, 2)
  assert.equal(vm.weeks.length, 7)
  assert.equal(vm.days.length, 4, "2026-02 从周日开始、28 天，正好 4 整行")
  assert.ok(vm.days.every(function (row) { return row.length === 7 }))
  const cells = vm.days.reduce(function (a, b) { return a.concat(b) }, [])
  const day15 = cells.filter(function (c) { return c && c.day === 15 })[0]
  assert.equal(day15.done, 1)
  assert.equal(day15.hasLearning, true)
  assert.equal(day15.isToday, true)
  assert.equal(vm.streak, 3)
  assert.equal(vm.totalDays, 12)
  assert.equal(vm.monthPct, 40)
  assert.equal(vm.habits.length, 4)
  assert.equal(vm.projects.length, seedData.CORE_PROJECTS.filter(function (p) { return p.year === 2026 }).length)
})

test("年份/月份切换跨年回绕，项目列表随年份变化", function () {
  const core = makeCore()
  core.shiftMonth(-2)
  const vm = core.view()
  assert.equal(vm.year, 2025)
  assert.equal(vm.month, 12)
  core.shiftYear(1)
  assert.equal(core.view().year, 2026)
  assert.equal(core.view().config.year, 2026)
})

test("打卡与当日编辑写回 store 并同步视图；view() 每次返回新对象", function () {
  const store = makeStore()
  const core = makeCore(store)
  core.quickCheck("h-algo")
  assert.equal(store.getDay(2026, 2, 15).checks["h-algo"], true)
  core.openDay(20)
  core.setNote("学了图算法")
  core.toggleLearning()
  core.saveDay()
  assert.equal(store.getDay(2026, 2, 20).note, "学了图算法")
  assert.equal(store.getDay(2026, 2, 20).hasLearning, true)
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.days, b.days)
  assert.notEqual(a.days[0], b.days[0])
})
