"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (initial) {
  return harness.loadCore("shared/features/settings").create({
    store: fakes.createFakeObjectStore(initial)
  })
}

const FULL = {
  theme: "auto",
  primaryColor: "sky",
  enableHaptics: true,
  enableDailyReminder: true,
  reminderTime: "09:00",
  profile: { nickname: "DevBencHer", role: "全栈工程师", bio: "bio", motto: "motto", yearsOfExperience: 3 },
  schemaVersion: 1
}

test("view() 返回设置快照与主题/颜色选项（对象存储）", function () {
  const core = makeCore(FULL)
  const vm = core.view()
  assert.equal(vm.theme, "auto")
  assert.equal(vm.primaryColor, "sky")
  assert.equal(vm.profile.nickname, "DevBencHer")
  assert.equal(vm.themes.length, 3)
  assert.equal(vm.themes[2].key, "auto")
  assert.equal(vm.colors.length, 5)
  assert.equal(vm.colors[0].key, "sky")
  assert.equal(vm.haptics, true)
})

test("updateTheme() 写入存储并返回新 vm（core 不管 withTheme）", function () {
  const core = makeCore(FULL)
  const vm = core.updateTheme("dark")
  assert.equal(vm.theme, "dark")
  assert.equal(vm.themes.filter(function (t) { return t.key === "dark" })[0].active, true)
  assert.equal(core.view().theme, "dark")
})

test("updateTheme() 也支持主色更新", function () {
  const core = makeCore(FULL)
  const vm = core.updateTheme("light", "violet")
  assert.equal(vm.theme, "light")
  assert.equal(vm.primaryColor, "violet")
  assert.equal(vm.colors.filter(function (c) { return c.key === "violet" })[0].active, true)
})

test("updateProfile() 合并写入资料，昵称非空校验", function () {
  const core = makeCore(FULL)
  const vm = core.updateProfile({ nickname: "新昵称", role: "架构师" })
  assert.equal(vm.profile.nickname, "新昵称")
  assert.equal(vm.profile.role, "架构师")
  assert.equal(vm.profile.motto, "motto", "未提交字段保留")
  assert.equal(core.view().profile.nickname, "新昵称")
  assert.equal(core.updateProfile({ nickname: "   " }).profile.nickname, "新昵称", "空昵称不写入")
  assert.equal(core.updateProfile(null).profile.nickname, "新昵称")
})

test("view() 每次返回全新对象，get() 快照不外泄", function () {
  const core = makeCore(FULL)
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.profile, b.profile)
  assert.notEqual(a.themes, b.themes)
  a.profile.nickname = "篡改"
  assert.equal(core.view().profile.nickname, "DevBencHer")
})
