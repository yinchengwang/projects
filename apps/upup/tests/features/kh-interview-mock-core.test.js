"use strict"
/* kh-interview-mock-core.test.js —— 模拟面试逻辑核：评分规则 + mockInterviews 历史 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const LONG_ANSWER = "首先， HTTPS 通过 TLS 握手协商加密套件；其次，用非对称加密交换对称密钥；然后，后续通信用对称密钥加密，兼顾安全与效率。综上，安全来自证书与密钥交换，高效来自对称加密。"

function makeStore () {
  const store = fakes.createFakeListStore([])
  store.addSession = function (input) {
    return store.add(Object.assign({ date: "2026-01-01", questions: [], totalScore: 0 }, input))
  }
  store.deleteSession = function (id) { return store.remove(id) }
  store.getSessionById = function (id) { return store.find(id) }
  return store
}

function makeCore (store) {
  const seedData = {
    INTERVIEW_BANK: {
      interview: [{ id: "ib-i-1", question: "HTTPS 握手", answer: "要点", difficulty: "中级" }],
      algorithm: [{ id: "ib-a-1", question: "二分查找", answer: "思路", difficulty: "初级" }]
    }
  }
  return harness.loadCore("shared/features/knowledge/interview-mock").create({
    store: store || makeStore(), seedData: seedData
  })
}

test("evaluate() 按真实规则评分：短答案扣分、结构化加分", function () {
  const mod = harness.loadCore("shared/features/knowledge/interview-mock")
  const short = mod.evaluate("短")
  assert.equal(short.score, 60)
  assert.ok(short.suggestions.some(function (s) { return s.indexOf("过于简短") >= 0 }))
  const structured = mod.evaluate(LONG_ANSWER)
  assert.equal(structured.score, 90)
  assert.equal(structured.suggestions.length, 0)
  assert.ok(structured.feedback.indexOf("条理清晰") >= 0)
})

test("配置→抽题→交卷：评分写入 store，报告与历史同步", function () {
  const store = makeStore()
  const core = makeCore(store)
  assert.equal(core.view().step, "config")
  core.pick("role", "后端开发")
  core.pick("count", 2)
  core.pick("difficulty", "中级")
  let vm = core.start()
  assert.equal(vm.step, "interview")
  assert.equal(vm.questions.length, 2)
  assert.equal(vm.remaining, 20 * 60)
  core.answer(LONG_ANSWER)
  core.next()
  core.answer(LONG_ANSWER)
  vm = core.finish()
  assert.equal(vm.step, "result")
  assert.equal(store.count(), 1)
  assert.equal(store.getAll()[0].totalScore, 90)
  assert.equal(vm.result.questions.length, 2)
  assert.equal(vm.history.length, 1)
})

test("下一题/上一题导航，回配置与删除历史；view() 每次新对象", function () {
  const core = makeCore()
  core.start()
  core.next()
  assert.equal(core.view().index, 1)
  core.prev()
  assert.equal(core.view().index, 0)
  core.finish()
  const id = core.view().history[0].id
  core.deleteHistory(id)
  assert.equal(core.view().history.length, 0)
  core.backConfig()
  assert.equal(core.view().step, "config")
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.questions, b.questions)
})
