"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")
const dateUtil = require("../../shared/core/date.js")

function makeCore (items) {
  return harness.loadCore("shared/features/fitness").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 按日期倒序，并给出本周次数/时长/消耗（用 date.js 的 weekRange）", function () {
  const today = dateUtil.todayStr()
  const core = makeCore([
    { id: "f1", date: "2020-01-01", type: "cardio", name: "旧", durationMin: 60, calories: 600 },
    { id: "f2", date: today, type: "cardio", name: "晨跑", durationMin: 30, calories: 200 },
    { id: "f3", date: today, type: "strength", name: "举铁", durationMin: 45, calories: 300 }
  ])
  const vm = core.view()
  assert.equal(vm.items.length, 3)
  assert.equal(dateUtil.formatYMD(new Date(today)), today)
  assert.equal(vm.items[0].name, "晨跑", "同日按 createdAt 倒序，fake 注入顺序在前")
  assert.equal(vm.items[0].typeLabel, "有氧")
  assert.equal(vm.items[0].duration, "30 分钟")
  assert.equal(vm.weekCount, 2)
  assert.equal(vm.weekMinutes, 75)
  assert.equal(vm.weekCalories, 500)
  assert.equal(vm.count, 3)
})

test("本周统计排除非本周（含上周五/下一周）记录", function () {
  const lastFriday = dateUtil.formatYMD(new Date(Date.now() - 10 * 86400000))
  const core = makeCore([
    { id: "f1", date: lastFriday, type: "cardio", name: "旧", durationMin: 60, calories: 600 },
    { id: "f2", date: dateUtil.todayStr(), type: "cardio", name: "今天", durationMin: 20, calories: 100 }
  ])
  const vm = core.view()
  const week = dateUtil.weekRange()
  assert.ok(week.start <= week.end)
  assert.equal(vm.weekCount, 1, "只统计本周内的记录")
  assert.equal(vm.weekMinutes, 20)
  assert.equal(vm.weekCalories, 100)
})

test("weeklyCount() 单独返回本周次数，与 view 一致", function () {
  const today = dateUtil.todayStr()
  const core = makeCore([
    { id: "f1", date: today, type: "cardio", name: "跑", durationMin: 30 },
    { id: "f2", date: "2020-01-01", type: "cardio", name: "旧", durationMin: 30 }
  ])
  assert.equal(core.weeklyCount(), 1)
})

test("注入 today 后 weeklyStats 也用固定基准日期（跨周边界不随真实日期漂移）", function () {
  const store = fakes.createFakeListStore([
    { id: "f1", date: "2026-12-06", type: "cardio", name: "上周日", durationMin: 30, calories: 100 },
    { id: "f2", date: "2026-12-07", type: "cardio", name: "本周一", durationMin: 40, calories: 200 }
  ])
  const core = harness.loadCore("shared/features/fitness").create({
    today: function () { return "2026-12-10" },
    store: store
  })
  // 2026-12-10 所在周是 12-07 ~ 12-13，12-06 是上一周的周日
  assert.equal(core.view().weekCount, 1, "只统计本周（含注入的周一），不含上周日")
  assert.equal(core.view().weekMinutes, 40)
  assert.equal(core.weeklyCount(), 1, "weeklyCount 也必须用注入的基准日期")
  const added = core.add({ name: "注入日", durationMin: 20 })
  assert.equal(added.items[0].date, "2026-12-10", "add 的默认日期仍取自注入的 today")
  assert.equal(added.weekCount, 2)
})

test("add() 写入今天日期并追加后视图同步", function () {
  const core = makeCore([])
  const vm = core.add({ name: "游泳", type: "sports", durationMin: 40, calories: 350 })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].date, dateUtil.todayStr())
  assert.equal(vm.items[0].typeLabel, "球类")
  assert.equal(vm.weekCount, 1)
  assert.equal(core.find(vm.items[0].id).durationMin, 40)
})

test("remove() 后视图同步，view() 每次返回全新对象", function () {
  const core = makeCore([
    { id: "f1", date: dateUtil.todayStr(), type: "cardio", name: "跑", durationMin: 30, createdAt: "2026-01-01T00:00:00.000Z" },
    { id: "f2", date: dateUtil.todayStr(), type: "cardio", name: "走", durationMin: 10, createdAt: "2026-01-02T00:00:00.000Z" }
  ])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  assert.equal(core.remove("f1").count, 1)
  assert.equal(core.find("f1"), null)
})
