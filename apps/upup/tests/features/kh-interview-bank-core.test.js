"use strict"
/* kh-interview-bank-core.test.js —— 面试题库逻辑核：object store + seed-data 静态题 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")
const seedData = require("../../shared/knowledge/seed-data.js")

function makeStore (initial) {
  const store = fakes.createFakeObjectStore(initial || { viewed: [], bookmarks: [] })
  store.getState = function () { return store.get() }
  store.markViewed = function (id) {
    const s = store.get()
    if (s.viewed.indexOf(id) < 0) { s.viewed.push(id); store.update({ viewed: s.viewed }) }
    return s
  }
  store.toggleBookmark = function (id) {
    const s = store.get()
    const i = s.bookmarks.indexOf(id)
    if (i >= 0) s.bookmarks.splice(i, 1)
    else s.bookmarks.push(id)
    store.update({ bookmarks: s.bookmarks })
    return s
  }
  store.isBookmarked = function (id) { return store.get().bookmarks.indexOf(id) >= 0 }
  store.isViewed = function (id) { return store.get().viewed.indexOf(id) >= 0 }
  return store
}

function makeCore (store) {
  return harness.loadCore("shared/features/knowledge/interview-bank").create({
    store: store || makeStore(), seedData: seedData, bank: "algorithm"
  })
}

test("view() 返回算法题库与分类，viewed/bookmarked 状态来自 object store", function () {
  const vm = makeCore().view()
  assert.equal(vm.bank, "algorithm")
  assert.equal(vm.list.length, seedData.INTERVIEW_BANK.algorithm.length)
  assert.ok(vm.categories.indexOf("数组") >= 0)
  assert.equal(vm.viewedCount, 0)
  assert.equal(vm.list[0].question, seedData.INTERVIEW_BANK.algorithm[0].question)
  assert.equal(vm.list[0].bookmarked, false)
})

test("已读/收藏标记写入 object store，筛选与只看收藏生效", function () {
  const store = makeStore()
  const core = makeCore(store)
  core.open("ib-a-1")
  assert.equal(store.get().viewed.indexOf("ib-a-1") >= 0, true, "打开记录已浏览")
  core.toggleBookmark("ib-a-1")
  assert.equal(store.get().bookmarks.indexOf("ib-a-1") >= 0, true)
  core.search("二分")
  assert.equal(core.view().list.length, 1)
  core.search("")
  core.filterCategory("数组")
  assert.equal(core.view().list.length, 1)
  core.filterCategory("")
  core.showBookmarks(true)
  const vm = core.view()
  assert.equal(vm.list.length, 1)
  assert.equal(vm.list[0].id, "ib-a-1")
  assert.equal(vm.current.bookmarked, true)
})

test("切换题库到后端、开关分类、view() 每次新对象", function () {
  const core = makeCore()
  core.switchBank("interview")
  assert.equal(core.view().bank, "interview")
  assert.equal(core.view().list.length, seedData.INTERVIEW_BANK.interview.length)
  core.pickCategory(seedData.INTERVIEW_BANK.interview[0].category)
  assert.equal(core.view().list.length >= 1, true)
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.list, b.list)
  assert.notEqual(a.list[0], b.list[0])
})
