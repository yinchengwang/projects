"use strict"
/* kh-quiz-browser.test.js —— 题库练习浏览器层：源页面 class、点击后状态同步、tab 真的换内容 */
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

/** 按 data-mode 点 tab（tab 文案不再作为唯一定位手段） */
function clickTab (container, mode) {
  const tab = collectByClass(container, "kh-tab").filter(function (t) {
    return t.getAttribute("data-mode") === mode
  })[0]
  assert.ok(tab, "应有 " + mode + " tab")
  tab.fire("click", {})
  return tab
}

test("mount 渲染源页面真实结构 kh-page/kh-tabs/kh-option/kh-result", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.ok(collectByClass(r.container, "kh-tab").length >= 3)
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

test("tab 真的切模式：写 core.state.mode 并高亮当前 tab", function () {
  let changed = 0
  const store = fakes.createFakeObjectStore({ answers: [], plans: [] })
  const bridge = harness.loadBrowser("shared/features/knowledge/quiz")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, {
    store: store, bank: BANK, onChanged: function () { changed++ }
  })
  let tabs = collectByClass(container, "kh-tab")
  assert.equal(tabs.length, 3, "只渲染 core 真有数据的 3 个 tab（题目列表无数据，不放装饰按钮）")
  assert.deepEqual(tabs.map(function (t) { return t.getAttribute("data-mode") }), ["plan", "wrong", "stats"])
  assert.ok(String(tabs[0].className).indexOf("is-active") >= 0, "默认「今日计划」高亮")

  clickTab(container, "wrong")
  assert.equal(handle.core.state.mode, "wrong", "点击应真的切到错题本")
  tabs = collectByClass(container, "kh-tab")
  assert.ok(String(tabs[1].className).indexOf("is-active") >= 0, "错题本 tab 高亮")
  assert.equal(String(tabs[0].className).indexOf("is-active"), -1, "旧 tab 取消高亮")
  assert.ok(changed >= 1)
  handle.unmount()
})

test("三个 tab 的 DOM 内容互不相同（不是只换高亮）", function () {
  const r = mountWith()

  // plan：答题面板 —— 有选项与题干
  const planText = r.container.textContent
  assert.equal(collectByClass(r.container, "kh-option").length, 4, "plan 态有选项")
  assert.ok(planText.indexOf("题一") >= 0)
  assert.ok(planText.indexOf("错题本是空的") < 0)
  assert.equal(collectByClass(r.container, "stat-grid").length, 0, "plan 态没有统计块")

  // 先答错一题，错题本才有内容可渲染
  collectByClass(r.container, "kh-option")[0].fire("click", {})
  findByText(r.container, "提交答案").fire("click", {})
  clickTab(r.container, "wrong")
  const wrongText = r.container.textContent
  assert.notEqual(wrongText, planText, "错题本文案必须与答题不同")
  assert.equal(collectByClass(r.container, "kh-option").length, 0, "错题本没有选项")
  assert.equal(collectByClass(r.container, "kh-option").length, 0)
  assert.ok(wrongText.indexOf("错题本 · 1 题") >= 0, "错题本列出 1 题")
  assert.ok(wrongText.indexOf("上次作答：A") >= 0, "错题本显示上次错误选项")
  assert.equal(collectByClass(r.container, "kh-list-row").length, 1, "错题本是一行一条")

  clickTab(r.container, "stats")
  const statsText = r.container.textContent
  assert.notEqual(statsText, planText, "统计文案必须与答题不同")
  assert.notEqual(statsText, wrongText, "统计文案必须与错题本不同")
  assert.equal(collectByClass(r.container, "stat-grid").length, 1, "统计态有 stat-grid")
  assert.equal(collectByClass(r.container, "kh-option").length, 0, "统计态没有选项")
  assert.ok(statsText.indexOf("本轮已答") >= 0)
  assert.ok(statsText.indexOf("1") >= 0, "本轮已答 1 题")

  // 切回 plan 恢复答题面板（内容确实换回来了，不是一次性的）
  clickTab(r.container, "plan")
  assert.equal(collectByClass(r.container, "kh-option").length, 4, "切回 plan 恢复选项")
  r.handle.unmount()
})
