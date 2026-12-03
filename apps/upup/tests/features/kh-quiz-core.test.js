"use strict"
/* kh-quiz-core.test.js —— 题库练习逻辑核：真实字段 stem/options/answer 与简报口径的映射 */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

function bank () {
  return [
    {
      id: "q1", stack: "c", type: "选择题", difficulty: "入门",
      stem: "TCP 三次握手的第二步是？", options: ["A. SYN", "B. SYN+ACK", "C. ACK", "D. FIN"],
      answer: "B", explanation: "服务端回 SYN+ACK"
    },
    {
      id: "q2", stack: "cpp", type: "判断题", difficulty: "初级",
      stem: "构造函数可以是虚函数。", options: null, answer: false, explanation: "构造期间虚表未建立"
    }
  ]
}

function makeCore (questions, initial) {
  return harness.loadCore("shared/features/knowledge/quiz").create({
    store: fakes.createFakeObjectStore(initial || { answers: [], plans: [] }),
    bank: questions || bank()
  })
}

test("view() 给出一道题与四个选项，进度从零开始", function () {
  const vm = makeCore().view()
  assert.equal(vm.quiz.id, "q1")
  assert.equal(vm.quiz.question, "TCP 三次握手的第二步是？")
  assert.equal(vm.quiz.options.length, 4)
  assert.equal(vm.quiz.options[1].letter, "B")
  assert.equal(vm.progress.answered, 0)
  assert.equal(vm.progress.total, 2)
})

test("answer() 判分、写入对象 store 并推进进度", function () {
  const store = fakes.createFakeObjectStore({ answers: [], plans: [] })
  const core = harness.loadCore("shared/features/knowledge/quiz").create({ store: store, bank: bank() })
  const vm = core.answer("B")
  assert.equal(vm.lastResult.correct, true)
  assert.equal(vm.progress.answered, 1)
  assert.equal(vm.progress.correct, 1)
  assert.equal(store.get().answers.length, 1, "应写入对象存储 answers")
  assert.equal(store.get().answers[0].userAnswer, "B")
})

test("答错进错题本，视图每次返回全新对象", function () {
  const core = makeCore([bank()[0]])
  const vm = core.answer("A")
  assert.equal(vm.lastResult.correct, false)
  assert.equal(vm.wrongBook.length, 1)
  assert.equal(vm.wrongBook[0].id, "q1")
  const a = core.view()
  const b = core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.quiz, b.quiz)
  assert.notEqual(a.quiz.options, b.quiz.options)
})

test("错题本记录错误选项与错误时间，答对其它题后历史保留", function () {
  const core = makeCore()
  const wrong = core.answer("A")
  assert.equal(wrong.wrongBook.length, 1)
  assert.equal(wrong.wrongBook[0].id, "q1")
  assert.equal(wrong.wrongBook[0].lastAnswer, "A")
  assert.equal(typeof wrong.wrongBook[0].wrongAt, "string")
  assert.ok(wrong.wrongBook[0].wrongAt.length > 0)

  core.next()
  const right = core.answer("F")
  assert.equal(right.wrongBook.length, 1, "答对不清除历史错题")
  assert.equal(right.wrongBook[0].lastAnswer, "A")
  assert.equal(right.wrongBook[0].wrongAt, wrong.wrongBook[0].wrongAt)
})

test("判断题选项与下一题推进", function () {
  const core = makeCore()
  core.answer("A")
  core.next()
  const vm = core.view()
  assert.equal(vm.quiz.id, "q2")
  assert.equal(vm.quiz.options[0].letter, "T")
  assert.equal(vm.quiz.options[1].text, "错误")
  assert.equal(vm.lastResult, null)
})

test("view() 带 mode 与 4 个 tab 的 active 状态，setMode 切换并拒绝非法值", function () {
  const core = makeCore()
  const vm = core.view()
  assert.equal(vm.mode, "plan")
  assert.equal(vm.modes.length, 4)
  assert.deepEqual(vm.modes.map(function (m) { return m.key }), ["plan", "list", "wrong", "stats"])
  assert.equal(vm.modes[0].active, true)
  assert.equal(vm.modes[1].active, false)

  const next = core.setMode("wrong")
  assert.equal(next.mode, "wrong")
  assert.deepEqual(next.modes.filter(function (m) { return m.active }).map(function (m) { return m.key }), ["wrong"])
  assert.equal(core.setMode("nope").mode, "wrong", "非法模式不应改动当前模式")
})
