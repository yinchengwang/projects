"use strict"
/* kh-quiz-browser.test.js —— 题库练习浏览器层：源页面 class 与点击后状态同步 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const BANK = [
  { id: "q1", stack: "c", type: "选择题", difficulty: "入门", stem: "题一", options: ["A. a", "B. b", "C. c", "D. d"], answer: "B", explanation: "解析一" },
  { id: "q2", stack: "cpp", type: "判断题", difficulty: "初级", stem: "题二", options: null, answer: true, explanation: "" }
]

function mountWith (opts) {
  const store = fakes.createFakeObjectStore({ answers: [], plans: [] })
  const bridge = harness.loadBrowser("shared/features/knowledge/quiz")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store, bank: BANK }, (opts || {}).mountOpts || {}))
  return { handle: handle, container: container, store: store, changed: (opts || {}).changed || 0 }
}

function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

function findByText (node, text) {
  function walk (n) {
    if (n._text === text) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

test("mount 渲染源页面真实结构 kh-page/kh-tabs/kh-option/kh-result", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.ok(collectByClass(r.container, "kh-tab").length >= 4)
  assert.equal(collectByClass(r.container, "kh-option").length, 4)
  assert.equal(collectByClass(r.container, "kh-result").length, 1)
  const texts = r.container.textContent
  assert.ok(texts.indexOf("题一") >= 0)
})

test("点击选项后提交：store 写入 answers，DOM 出 resultado 并触发 onChanged", function () {
  let changed = 0
  const store = fakes.createFakeObjectStore({ answers: [], plans: [] })
  const bridge = harness.loadBrowser("shared/features/knowledge/quiz")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, {
    store: store, bank: BANK, onChanged: function () { changed++ }
  })
  const options = collectByClass(container, "kh-option")
  options[1].fire("click", {})
  findByText(container, "提交答案").fire("click", {})
  assert.equal(store.get().answers.length, 1)
  assert.equal(store.get().answers[0].correct, true)
  assert.ok(container.textContent.indexOf("答对了") >= 0)
  assert.ok(container.textContent.indexOf("正确答案：B") >= 0)
  assert.equal(changed, 2, "选项与提交各触发一次 onChanged")
  handle.unmount()
})

test("下一题推进，unmount 后 refresh 不再重绘", function () {
  const r = mountWith()
  const options = collectByClass(r.container, "kh-option")
  options[0].fire("click", {})
  findByText(r.container, "提交答案").fire("click", {})
  findByText(r.container, "下一题").fire("click", {})
  assert.ok(r.container.textContent.indexOf("题二") >= 0)
  assert.equal(collectByClass(r.container, "kh-option").length, 2)
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
