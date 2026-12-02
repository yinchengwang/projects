"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/interview").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 返回题目、难度/分类/复习次数字段", function () {
  const core = makeCore([
    { id: "q1", question: "虚拟 DOM？", answer: "对象树", category: "frontend", difficulty: "hard", starred: true, reviewCount: 3, createdAt: new Date().toISOString() },
    { id: "q2", question: "三次握手？", answer: "SYN", category: "backend", difficulty: "med", reviewCount: 0 }
  ])
  const vm = core.view()
  assert.equal(vm.items.length, 2)
  assert.equal(vm.items[0].question, "虚拟 DOM？")
  assert.equal(vm.items[0].difficultyLabel, "困难")
  assert.equal(vm.items[0].excerpt, "对象树")
  assert.equal(vm.items[0].reviewCount, 3)
  assert.equal(vm.items[0].starred, true)
  assert.equal(vm.starredCount, 1)
  assert.equal(vm.count, 2)
})

test("add() 追加后 view() 里出现新题目", function () {
  const core = makeCore([])
  const vm = core.add({ question: "新题？", answer: "答案", difficulty: "easy", category: "ai" })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].question, "新题？")
  assert.equal(vm.items[0].difficultyLabel, "简单")
})

test("toggle(id) 收藏/取消收藏后视图同步", function () {
  const core = makeCore([{ id: "q1", question: "q", answer: "a", category: "other", difficulty: "med", starred: false }])
  assert.equal(core.toggle("q1").items[0].starred, true)
  assert.equal(core.toggle("q1").items[0].starred, false)
})

test("toggleReview(id) 复习计数 +1 并记录日期", function () {
  const core = makeCore([{ id: "q1", question: "q", answer: "a", category: "other", difficulty: "med", reviewCount: 1 }])
  const vm = core.toggleReview("q1")
  assert.equal(vm.items[0].reviewCount, 2)
  assert.equal(typeof core.find("q1").lastReviewed, "string")
})

test("update()/remove() 后视图同步，view() 每次返回全新对象", function () {
  const core = makeCore([
    { id: "q1", question: "旧", answer: "a", category: "other", difficulty: "med", starred: false, createdAt: "2026-01-01T00:00:00.000Z" },
    { id: "q2", question: "收藏", answer: "b", category: "other", difficulty: "med", starred: true, createdAt: "2026-01-02T00:00:00.000Z" }
  ])
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.items, b.items)
  assert.notEqual(a.items[0], b.items[0])
  assert.equal(a.items[0].question, "收藏", "收藏优先")
  assert.equal(core.update("q1", { question: "新" }).items.filter(function (i) { return i.id === "q1" })[0].question, "新")
  assert.equal(core.remove("q2").count, 1)
})
