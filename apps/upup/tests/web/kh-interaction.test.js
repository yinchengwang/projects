"use strict"
/**
 * kh-interaction.test.js —— knowledge 页面交互断言（补充层）
 *
 * 旧 kh-view / kh-pages 只验证「渲染出元素、事件方法改 data」，这里补两层：
 *   1. dom-stub 桩路径：root 无 querySelector → features 为空 → 验证页面薄包装
 *      与 stores 兜底快照（Task 10 已批准的裁决范式，不强行断言 feature.core）。
 *   2. 浏览器路径：造带 querySelector 的 root → onMount 挂上功能类 → setData
 *      整树重挂后实例数不增（验证 remounting 守卫与幂等包装）。
 */
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("./dom-stub.js")
dom.install()
const h = require("./kh-harness.js")
const stub = require("./kh-stub.js")
stub.installLocalStorage()

const stores = require("../../shared/knowledge/stores.js")
const seedData = require("../../shared/knowledge/seed-data.js")

test("quiz 薄包装答错一题，错题本长度 +1", function () {
  const beforeIds = stores.quizzes.getWrongBook().map(function (w) { return w.questionId })
  const choice = seedData.QUIZ_BANK.filter(function (q) {
    return q.type === "选择题" && Array.isArray(q.options) && q.options.length > 1 && beforeIds.indexOf(q.id) < 0
  })[0]
  assert.ok(choice, "题库应有一道未答错过的选择题")

  const page = h.createPage("pages/learn/quiz/index")
  page.onMount(global.document.createElement("div"))
  // 桩下无容器：features 为空，data 快照来自 stores。
  assert.equal(page.features.length, 0)
  assert.ok(page.data.plan && page.data.plan.total > 0, "今日计划快照应来自 stores")

  const before = stores.quizzes.getWrongBook().length
  const right = String(choice.answer).charAt(0)
  const wrong = right === "A" ? "B" : "A"

  h.tap(page, "onAnswerOne", { id: choice.id })
  assert.equal(page.data.mode, "quiz")
  assert.ok(page.data.options.length > 0, "选项应渲染到 data 快照")
  h.tap(page, "onPickOption", { letter: wrong })
  page.onSubmit()
  assert.equal(stores.quizzes.getWrongBook().length, before + 1, "错题本应 +1")
})

test("quiz 浏览器路径挂上功能类，setData 重挂不累加", function () {
  const page = h.createPage("pages/learn/quiz/index")
  const root = global.document.createElement("div")
  // dom-stub 的节点没有 querySelector，手动委托 document.querySelector。
  root.querySelector = function (selector) { return global.document.querySelector(selector) }

  page.onLoad()
  page.state = Object.assign({}, page.data)
  root.appendChild(page.render(page.state))
  page.onMount(root)

  assert.ok(page.features.length >= 1, "quiz 页应挂上题库功能")
  const feature = page.features[0]
  assert.equal(typeof feature.core.answer, "function")
  const mountedCount = page.features.length
  page.setData({ query: "abc" })
  assert.equal(page.features.length, mountedCount, "setData 触发重挂后实例数不应增长")
})
