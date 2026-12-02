"use strict"
/* kh-radar-browser.test.js —— 技术雷达浏览器层：注入 createRadar 工厂 */
const test = require("node:test")
const assert = require("node:assert/strict")
const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const seedData = require("../../shared/knowledge/seed-data.js")
const radarLayout = require("../../shared/knowledge/radar-layout.js")

function fakeFactory () {
  const calls = []
  const instance = { attachCanvas: function () { calls.push("attach") }, destroy: function () { calls.push("destroy") } }
  function createRadar (config) { calls.push({ config: config }); return instance }
  return { createRadar: createRadar, calls: calls }
}

function mountWith (opts) {
  const factory = fakeFactory()
  const bridge = harness.loadBrowser("shared/features/knowledge/radar")
  dom.install()
  const container = global.document.createElement("div")
  const quizStore = { getProgress: function () { return { total: 4, answered: 2 } } }
  const knowledgeStore = {
    getGaps: function () { return { "算法": { level: 40, target: 80 } } }
  }
  const handle = bridge.mount(container, Object.assign({
    seedData: seedData, quizStore: quizStore, knowledgeStore: knowledgeStore,
    radarModule: radarLayout, box: { width: 400, height: 400 }, createRadar: factory.createRadar
  }, (opts || {}).mountOpts || {}))
  return { handle: handle, container: container, factory: factory, changed: (opts || {}).changed || 0 }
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

test("mount 渲染 kh-page/kh-tabs/kh-canvas 并把坐标交给注入工厂", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "kh-page").length, 1)
  assert.ok(collectByClass(r.container, "kh-tab").length >= 3)
  assert.equal(collectByClass(r.container, "kh-canvas").length, 1)
  const creates = r.factory.calls.filter(function (c) { return c && c.config })
  assert.equal(creates.length, 1)
  assert.equal(creates[0].config.mode, "quadrant")
  assert.equal(creates[0].config.items.length, 18)
})

test("模式切到 stack 后工厂收到 stack 配置，象限 chip 更新 list", function () {
  let changed = 0
  const bridge = harness.loadBrowser("shared/features/knowledge/radar")
  dom.install()
  const container = global.document.createElement("div")
  const factory = fakeFactory()
  const handle = bridge.mount(container, {
    seedData: seedData,
    quizStore: { getProgress: function () { return { total: 4, answered: 2 } } },
    knowledgeStore: { getGaps: function () { return {} } },
    radarModule: radarLayout, box: { width: 400, height: 400 }, createRadar: factory.createRadar,
    onChanged: function () { changed++ }
  })
  const tabs = collectByClass(container, "kh-tab")
  tabs[1].fire("click", { currentTarget: { dataset: { mode: "stack" } } })
  assert.equal(handle.core.view().mode, "stack")
  const creates = factory.calls.filter(function (c) { return c && c.config })
  assert.equal(creates[creates.length - 1].config.mode, "stack")
  assert.ok(changed >= 1)
})

test("unmount 调用工厂 destroy，容器清空且 refresh 不再重绘", function () {
  const r = mountWith()
  r.handle.unmount()
  assert.ok(r.factory.calls.some(function (c) { return c === "destroy" }))
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})
