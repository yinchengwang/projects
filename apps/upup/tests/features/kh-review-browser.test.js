"use strict"
/* kh-review-browser.test.js —— 复习浏览器层：src tab/评分/表单的 class 与双变 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")
const review = require("../../shared/knowledge/review.js")

const NOW = "2026-06-01T00:00:00.000Z"
const RECORDS = [
  { id: "r1", question: "TCP 握手", answer: "三次", domain: "计算机网络", easiness: 2.5, interval: 1, repetitions: 0, nextReviewDate: "2026-05-01T00:00:00.000Z", lastReviewDate: "", createdAt: "2026-04-01T00:00:00.000Z" },
  { id: "r2", question: "B+ 树", answer: "范围查询", domain: "数据库", easiness: 2.5, interval: 6, repetitions: 2, nextReviewDate: "2026-07-01T00:00:00.000Z", lastReviewDate: "", createdAt: "2026-04-01T00:00:00.000Z" }
]

function makeStore () {
  const store = fakes.createFakeListStore(RECORDS)
  store.addRecord = function (input) { return store.add(review.createReview(input)) }
  store.rateReview = function (id, q) {
    const rec = store.find(id)
    return store.update(id, review.calculateNextReview(rec, q))
  }
  return store
}

function mountWith (opts) {
  const store = makeStore()
  const bridge = harness.loadBrowser("shared/features/knowledge/review")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({
    store: store, reviewModule: review, nowIso: NOW
  }, opts || {}))
  return { handle: handle, container: container, store: store }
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
      const f = walk(c)
      if (f) return f
    }
    return null
  }
  return walk(node)
}

test("mount 渲染 kh-page/kh-tabs/kh-quiz-meta/kh-quality-row 等源页面结构", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.ok(collectByClass(r.container, "kh-tab").length >= 3)
  assert.equal(collectByClass(r.container, "stat-grid").length, 1)
  assert.ok(r.container.textContent.indexOf("TCP 握手") >= 0)
  assert.ok(findByText(r.container, "显示答案"))
})

test("显示答案 → 评分：store 按 SM-2 更新，DOM 重绘并触发 onChanged", function () {
  let changed = 0
  const r = mountWith({ onChanged: function () { changed++ } })
  findByText(r.container, "显示答案").fire("click", {})
  assert.equal(collectByClass(r.container, "kh-quality-row").length, 1)
  const q0 = findByText(r.container, "0 · 完全忘了")
  assert.ok(q0)
  q0.fire("click", { currentTarget: { dataset: { q: "0" } } })
  assert.equal(r.store.find("r1").interval, 1)
  assert.ok(r.store.find("r1").easiness < 2.5)
  assert.ok(changed >= 1)
})

test("新增卡片表单保存写入 store，unmount 后 refresh 不再重绘", function () {
  const r = mountWith()
  findByText(r.container, "新增卡片").fire("click", {})
  const inputs = collectByClass(r.container, "kh-input").concat(collectByClass(r.container, "kh-textarea"))
  assert.ok(inputs.length >= 2)
  inputs[0].value = "新卡"
  inputs[0].fire("input", { target: { value: "新卡" } })
  inputs[1].fire("input", { target: { value: "答案" } })
  findByText(r.container, "保存").fire("click", {})
  assert.equal(r.store.count(), 3)
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
