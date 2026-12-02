"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")
const dateUtil = require("../../shared/core/date.js")

function makeCore (items) {
  return harness.loadCore("shared/features/schedule").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 未完成在前按开始时间升序，并给出今日/未完成计数", function () {
  const today = dateUtil.todayStr()
  const core = makeCore([
    { id: "e1", title: "已完成", startAt: "2026-10-22T09:00:00", done: true },
    { id: "e2", title: "今天晚", startAt: today + "T18:00:00", done: false },
    { id: "e3", title: "今天早", startAt: today + "T08:00:00", done: false }
  ])
  const vm = core.view()
  assert.deepEqual(vm.items.map(function (i) { return i.title }), ["今天早", "今天晚", "已完成"])
  assert.equal(vm.items[0].timeLabel, "08:00")
  assert.equal(vm.items[0].dateLabel, "今天")
  assert.equal(vm.items[0].isToday, true)
  assert.equal(vm.todayCount, 2)
  assert.equal(vm.openCount, 2)
  assert.equal(vm.count, 3)
})

test("byDate() 按日期分组（键用 date.js 的 todayStr 口径）", function () {
  const today = dateUtil.todayStr()
  const core = makeCore([
    { id: "e1", title: "今天早", startAt: today + "T08:00:00", done: false },
    { id: "e2", title: "今天晚", startAt: today + "T18:00:00", done: false },
    { id: "e3", title: "明天", startAt: "2099-01-01T10:00:00", done: false }
  ])
  const groups = core.byDate()
  assert.ok(Array.isArray(groups))
  assert.equal(groups.length, 2)
  assert.equal(groups[0].date, today)
  assert.equal(groups[0].dateLabel, dateUtil.humanDay(today))
  assert.equal(groups[0].items.length, 2)
  assert.equal(groups[0].items[0].timeLabel, "08:00")
  assert.equal(groups[1].date, "2099-01-01")
  assert.equal(groups[1].items.length, 1)
})

test("byDate() 按日期升序，不受 done 状态影响", function () {
  const core = makeCore([
    { id: "a", title: "今天已完成", startAt: "2026-12-02T09:00", done: true },
    { id: "b", title: "明天未完成", startAt: "2099-01-01T09:00", done: false }
  ])
  const groups = core.byDate()
  assert.equal(groups[0].date, "2026-12-02")
  assert.equal(groups[1].date, "2099-01-01")
})

test("add() 拼接 startAt 后追加；update()/remove() 视图同步", function () {
  const core = makeCore([])
  const vm = core.add({ title: "周会", date: "2026-11-01", time: "09:30", location: "线上" })
  assert.equal(vm.items.length, 1)
  assert.equal(core.find(vm.items[0].id).startAt, "2026-11-01T09:30:00")
  assert.equal(core.find(vm.items[0].id).done, false)
  assert.equal(core.update(vm.items[0].id, { title: "新周会" }).items[0].title, "新周会")
  assert.equal(core.remove(vm.items[0].id).count, 0)
})

test("toggle(id) 切换 done 后 todayCount/openCount 同步", function () {
  const today = dateUtil.todayStr()
  const core = makeCore([{ id: "e1", title: "a", startAt: today + "T09:00:00", done: false }])
  assert.equal(core.toggle("e1").todayCount, 0)
  assert.equal(core.view().openCount, 0)
  assert.equal(core.toggle("e1").todayCount, 1)
})

test("view() 每次返回全新对象，分组也不泄漏内部数组", function () {
  const core = makeCore([{ id: "e1", title: "a", startAt: dateUtil.todayStr() + "T09:00:00", done: false }])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  const g1 = core.byDate()
  const g2 = core.byDate()
  assert.notEqual(g1, g2)
  assert.notEqual(g1[0].items, g2[0].items)
})
