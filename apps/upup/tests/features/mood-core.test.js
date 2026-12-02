"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

/** 极简心情替身：只实现 core 需要的三个方法 */
function fakeMood () {
  const rows = []
  return {
    rows: rows,
    getAll: function () { return rows.slice() },
    getByDate: function (date) {
      return rows.find(function (r) { return r.date === date }) || null
    },
    upsertToday: function (payload) {
      const today = require("../../shared/core/date.js").todayStr()
      const found = rows.find(function (r) { return r.date === today })
      if (found) Object.assign(found, payload)
      else rows.push(Object.assign({ date: today }, payload))
    }
  }
}

test("view() 输出 5 级选项与当前选中级别", function () {
  const store = fakeMood()
  const core = harness.loadCore("shared/features/mood").create({ store: store })
  const vm = core.view()
  assert.equal(vm.levels.length, 5)
  assert.equal(vm.current, 0)
  assert.ok(vm.levels[0].label.indexOf("😞") >= 0 || vm.levels[0].label.length > 0)
})

test("set() 记录当天心情并让该级 active", function () {
  const store = fakeMood()
  const core = harness.loadCore("shared/features/mood").create({ store: store })
  const vm = core.set(3)
  assert.equal(vm.current, 3)
  assert.equal(vm.levels.filter(function (l) { return l.active }).length, 1)
  assert.equal(vm.levels[2].active, true)
  assert.equal(store.rows.length, 1)
})

test("同日再次 set 覆盖而不是新增", function () {
  const store = fakeMood()
  const core = harness.loadCore("shared/features/mood").create({ store: store })
  core.set(2)
  core.set(4)
  assert.equal(store.rows.length, 1)
  assert.equal(core.view().current, 4)
})
