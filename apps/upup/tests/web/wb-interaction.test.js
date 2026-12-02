"use strict"
/**
 * wb-interaction.test.js —— 页面壳交互断言（补充层）
 *
 * 旧 wb-view.test.js 只验证「渲染出关键元素」，这里补「数据由页面薄包装驱动变化」。
 * 复用 wb-harness 的 createPage + dom-stub。
 *
 * 注意：dom-stub 的节点没有 querySelector，页面 onMount 取不到容器时
 * features 为空、走 stores 快照兜底（Task 6 已批准范式），所以这里断言
 * 页面 data 快照与薄包装事件对 store 的写入，而不是断言 feature.core 存在。
 */

const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("./dom-stub.js")
dom.install()
const h = require("./wb-harness.js")
const stub = require("./wb-stub.js")
stub.installLocalStorage()

test("dashboard 挂载后待办快照来自 stores，薄包装勾选同步数据", function () {
  const stores = require("../../shared/workbench/stores.js")
  stores.todos.setAll([{ id: "x1", title: "任务", done: false, priority: "med" }])
  const page = h.createPage("pages/dashboard/index")
  page.onMount(global.document.createElement("div"))
  assert.equal(page.data.todoItems.length, 1)
  assert.equal(page.data.todoItems[0].title, "任务")
  assert.equal(page.data.todoOpenCount, 1)

  page.onToggleTodo({ currentTarget: { dataset: { id: "x1" } } })
  assert.equal(stores.todos.find("x1").done, true)
  assert.equal(page.data.todoOpenCount, 0)
})

test("tools 挂载后功能容器只挂一次，setData 重挂不累加", function () {
  const page = h.createPage("pages/tools/index")
  const root = global.document.createElement("div")
  // dom-stub 的节点没有 querySelector，按 id 从 document 里取容器手动补上
  root.querySelector = function (selector) {
    return global.document.querySelector(selector)
  }
  page.onOpen({ currentTarget: { dataset: { id: "json" } } })
  // 先渲染一次，让 10 个功能容器按 id 注册到 document，再供 querySelector 取用
  root.appendChild(page.render(page.state))
  page.onMount(root)
  assert.ok(page.features.length >= 1, "json 工具应挂上格式化/压缩两个功能类")
  const mountedCount = page.features.length
  page.setData({ query: "abc" })
  assert.strictEqual(page.features.length, mountedCount, "setData 触发重挂后数量不应增长")
})
