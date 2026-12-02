"use strict"
/* kh-interview-mock-browser.test.js —— 模拟面试浏览器层：配置/答题/报告/历史 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const LONG_ANSWER = "首先，HTTPS 通过 TLS 握手协商加密套件；其次，用非对称加密交换对称密钥；然后，后续通信用对称密钥加密，兼顾安全与效率。综上，安全来自证书与密钥交换，高效来自对称加密。"

function makeStore () {
  const store = fakes.createFakeListStore([])
  store.addSession = function (input) {
    return store.add(Object.assign({ date: "2026-01-01", questions: [], totalScore: 0 }, input))
  }
  store.deleteSession = function (id) { return store.remove(id) }
  store.getSessionById = function (id) { return store.find(id) }
  return store
}

function mountWith (opts) {
  const store = makeStore()
  const seedData = {
    INTERVIEW_BANK: {
      interview: [{ id: "ib-i-1", question: "HTTPS 握手", answer: "要点", difficulty: "中级" }],
      algorithm: [{ id: "ib-a-1", question: "二分查找", answer: "思路", difficulty: "初级" }]
    }
  }
  const bridge = harness.loadBrowser("shared/features/knowledge/interview-mock")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store, seedData: seedData }, opts || {}))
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

test("mount 渲染配置面板 kh-page/kh-chip/kh-btn 等源页面结构", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.ok(collectByClass(r.container, "kh-chip").length >= 8)
  assert.ok(findByText(r.container, "开始面试"))
  assert.ok(findByText(r.container, "历史记录 · 0 场"))
})

test("配置抽题→作答→交卷：评分写入 store，DOM 出评分报告并触发 onChanged", function () {
  let changed = 0
  const r = mountWith({ onChanged: function () { changed++ } })
  findByText(r.container, "开始面试").fire("click", {})
  assert.equal(r.handle.core.view().step, "interview")
  assert.ok(r.container.textContent.indexOf("HTTPS 握手") >= 0 || r.container.textContent.indexOf("二分查找") >= 0)
  const area = collectByClass(r.container, "kh-textarea")[0]
  area.fire("input", { target: { value: LONG_ANSWER } })
  findByText(r.container, "下一题 / 交卷").fire("click", {})
  const area2 = collectByClass(r.container, "kh-textarea")[0]
  if (area2) area2.fire("input", { target: { value: LONG_ANSWER } })
  findByText(r.container, "下一题 / 交卷").fire("click", {})
  assert.equal(r.store.count(), 1)
  assert.ok(r.container.textContent.indexOf("评分报告") >= 0)
  assert.ok(changed >= 1)
})

test("unmount 停止计时器并清空容器，refresh 不再重绘", function () {
  const r = mountWith()
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
