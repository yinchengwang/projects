"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")
const dateUtil = require("../../shared/core/date.js")

/** 注入 dispatcher：type → 对应 store 的 add；store 完全可注入 */
function makeCore () {
  const todos = fakes.createFakeListStore([])
  const insights = fakes.createFakeListStore([])
  const snippets = fakes.createFakeListStore([])
  const core = harness.loadCore("shared/features/capture").create({
    dispatcher: {
      todo: function (text) { todos.add({ title: text, done: false, priority: "med", category: "work", dueDate: dateUtil.todayStr() }) },
      insight: function (text) { insights.add({ content: text, tags: [], pinned: false, archived: false }) },
      snippet: function (text) { snippets.add({ title: text, code: text, description: "" }) }
    }
  })
  return { core: core, todos: todos, insights: insights, snippets: snippets }
}

test("view() 返回真实选项（todo/insight/note）与提示文案", function () {
  const r = makeCore()
  const vm = r.core.view()
  assert.deepEqual(vm.options.map(function (o) { return o.type }), ["todo", "insight", "note"])
  assert.equal(vm.options[0].label, "待办")
  assert.equal(vm.title, "快速捕获")
  assert.equal(vm.sub, "先记下来，稍后再整理。")
})

test("submit('todo', text) 分发到 todos store", function () {
  const r = makeCore()
  const vm = r.core.submit("todo", "  买咖啡  ")
  assert.equal(r.todos.count(), 1)
  assert.equal(r.todos.getAll()[0].title, "买咖啡")
  assert.equal(r.todos.getAll()[0].dueDate, dateUtil.todayStr())
  assert.equal(vm.lastType, "todo")
  assert.equal(vm.counts.todo, 1)
})

test("submit('insight', text) 分发到 insights store；snippet 走 snippet store", function () {
  const r = makeCore()
  r.core.submit("insight", "一个想法")
  r.core.submit("snippet", "代码")
  assert.equal(r.insights.getAll()[0].content, "一个想法")
  assert.equal(r.snippets.getAll()[0].title, "代码")
  assert.equal(r.core.view().counts.insight, 1)
  assert.equal(r.core.view().counts.snippet, 1)
})

test("空文本不写入；note 类型不创建数据（由页面打开编辑器）", function () {
  const r = makeCore()
  r.core.submit("todo", "   ")
  r.core.submit("note", "笔记")
  assert.equal(r.todos.count(), 0)
  assert.equal(r.insights.count(), 0)
  assert.equal(r.core.view().lastType, null)
})

test("未知类型不写入；view() 每次返回全新对象", function () {
  const r = makeCore()
  r.core.submit("unknown", "x")
  assert.equal(r.todos.count() + r.insights.count() + r.snippets.count(), 0)
  const a = r.core.view()
  const b = r.core.view()
  assert.notEqual(a, b)
  assert.notEqual(a.options, b.options)
  assert.notEqual(a.options[0], b.options[0])
})
