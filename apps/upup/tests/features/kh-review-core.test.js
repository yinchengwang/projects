"use strict"
/* kh-review-core.test.js —— 复习逻辑核：SM-2 直接调 review.js 的纯函数 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")
const review = require("../../shared/knowledge/review.js")

const NOW = "2026-06-01T00:00:00.000Z"
const RECORDS = [
  { id: "r1", question: "TCP 握手", answer: "三次", domain: "计算机网络", easiness: 2.5, interval: 1, repetitions: 0, nextReviewDate: "2026-05-01T00:00:00.000Z", lastReviewDate: "", createdAt: "2026-04-01T00:00:00.000Z" },
  { id: "r2", question: "B+ 树", answer: "范围查询", domain: "数据库", easiness: 2.5, interval: 6, repetitions: 2, nextReviewDate: "2026-07-01T00:00:00.000Z", lastReviewDate: "2026-05-25T00:00:00.000Z", createdAt: "2026-04-01T00:00:00.000Z" }
]

function makeCore () {
  return harness.loadCore("shared/features/knowledge/review").create({
    store: fakes.createFakeListStore(RECORDS),
    reviewModule: review,
    nowIso: NOW
  })
}

test("view() 待复习视图只给到期卡，统计来自 filterDue/isDue", function () {
  const vm = makeCore().view()
  assert.equal(vm.stats.due, 1)
  assert.equal(vm.stats.all, 2)
  assert.equal(vm.stats.done, 1)
  assert.equal(vm.list.length, 1)
  assert.equal(vm.list[0].id, "r1")
  assert.equal(vm.current.question, "TCP 握手")
  assert.equal(vm.current.next, "2026-05-01")
  assert.equal(vm.revealed, false)
})

test("审阅质量 <3 重置间隔，>=3 按 SM-2 推进并写回 store", function () {
  const store = fakes.createFakeListStore(RECORDS)
  store.addRecord = function (input) { return store.add(review.createReview(input)) }
  store.rateReview = function (id, q) {
    const rec = store.find(id)
    return store.update(id, review.calculateNextReview(rec, q))
  }
  const core = harness.loadCore("shared/features/knowledge/review").create({
    store: store, reviewModule: review, nowIso: NOW
  })
  core.reveal()
  let vm = core.rate(1)
  assert.equal(store.find("r1").interval, 1)
  assert.equal(store.find("r1").repetitions, 0)
  assert.ok(store.find("r1").easiness < 2.5)
  assert.equal(vm.stats.due, 0, "评分后该卡离开到期列表")

  core.switchTab("all")
  core.select("r2")
  core.reveal()
  vm = core.rate(4)
  assert.equal(store.find("r2").repetitions, 3)
  assert.ok(store.find("r2").interval > 6)
})

test("新增卡片走 createReview 补齐 SM-2 字段", function () {
  const store = fakes.createFakeListStore(RECORDS)
  store.addRecord = function (input) { return store.add(review.createReview(input)) }
  const core = harness.loadCore("shared/features/knowledge/review").create({
    store: store, reviewModule: review, nowIso: NOW
  })
  core.openAdd()
  core.setForm("question", "新卡")
  core.setForm("answer", "答案")
  const vm = core.saveCard()
  assert.equal(vm.stats.all, 3)
  const added = core.find(core.state.addedId)
  assert.equal(added.question, "新卡")
  assert.equal(added.easiness, 2.5, "createReview 补齐 SM-2 字段")
  assert.equal(added.repetitions, 0)
})

test("switchTab/select 每次 view() 返回全新对象", function () {
  const core = makeCore()
  core.switchTab("done")
  const vm = core.view()
  assert.equal(vm.list[0].id, "r2")
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.list, b.list)
  assert.notEqual(a.list[0], b.list[0])
})
