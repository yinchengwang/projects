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

test("注入自定义 radarModule 时 chip 文案仍取 shared 常量，core 注入语义不变", function () {
  // core 的注入语义保留：它仍读 radarModule 的元数据，所以这里给足元数据让 core 正常工作；
  // browser 的 chip 不得读注入模块 —— 若读了，文案/颜色会变成下面的假值。
  const fakeMeta = {}
  Object.keys(radarLayout.QUADRANT_META).forEach(function (k) {
    fakeMeta[k] = { label: "假-" + radarLayout.QUADRANT_META[k].label, color: "#000000" }
  })
  const fakeModule = {
    quadrantBubbles: radarLayout.quadrantBubbles,
    resolveCollisions: radarLayout.resolveCollisions,
    stackPolygon: radarLayout.stackPolygon,
    QUADRANT_ORDER: radarLayout.QUADRANT_ORDER,
    RING_ORDER: radarLayout.RING_ORDER,
    RING_META: radarLayout.RING_META,
    QUADRANT_META: fakeMeta
  }
  const r = mountWith({ mountOpts: { radarModule: fakeModule } })
  const chips = collectByClass(r.container, "kh-chip")
  assert.equal(chips.length, 4, "四个象限 chip 都渲染，未崩溃")
  assert.deepEqual(chips.map(function (c) { return c._text }), ["语言", "系统", "算法", "工程"])
  assert.deepEqual(chips.map(function (c) { return c.getAttribute("data-color") }),
    ["#0284C7", "#7F77DD", "#30A46C", "#F5A524"])
  assert.ok(r.handle.core.view().list[0].quadrantLabel.indexOf("假-") === 0,
    "core 仍使用注入模块的元数据（注入语义不变）")
})

test("unmount 调用工厂 destroy，容器清空且 refresh 不再重绘", function () {
  const r = mountWith()
  r.handle.unmount()
  assert.ok(r.factory.calls.some(function (c) { return c === "destroy" }))
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})

/** 目标节点是否在容器子树里（dom-stub 不维护 parentNode） */
function inContainer (root, target) {
  if (root === target) return true
  for (const c of (root.children || [])) {
    if (inContainer(c, target)) return true
  }
  return false
}

test("attachCanvas 时画布已在容器内（三个模式都要满足）", function () {
  const bridge = harness.loadBrowser("shared/features/knowledge/radar")
  dom.install()
  const container = global.document.createElement("div")
  const seen = []
  const handle = bridge.mount(container, {
    seedData: seedData,
    quizStore: { getProgress: function () { return { total: 4, answered: 2 } } },
    knowledgeStore: { getGaps: function () { return {} } },
    radarModule: radarLayout, box: { width: 400, height: 400 },
    createRadar: function () {
      return {
        attachCanvas: function (canvas) { seen.push(inContainer(container, canvas)) },
        destroy: function () {}
      }
    }
  })
  assert.deepEqual(seen, [true], "quadrant 模式 attachCanvas 时画布应在容器内")
  handle.core.mode("stack")
  handle.refresh()
  assert.deepEqual(seen, [true, true], "stack 模式同理")
  handle.unmount()
})
