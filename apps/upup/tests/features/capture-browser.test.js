"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const platform = require("../../shared/platform.js")

/** 捕获面板不依赖具体 store：注入 dispatcher 记录调用 */
function mountWith (opts) {
  const calls = []
  const dispatcher = {
    todo: function (text) { calls.push({ type: "todo", text: text }) },
    insight: function (text) { calls.push({ type: "insight", text: text }) }
  }
  const bridge = harness.loadBrowser("shared/features/capture")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({
    dispatcher: dispatcher,
    onChanged: function () { calls.push({ type: "changed" }) },
    onClose: function () { calls.push({ type: "closed" }) }
  }, opts || {}))
  return { handle: handle, container: container, calls: calls }
}

test("mount 渲染捕获浮层与三个真实选项（class 逐字沿用源页面）", function () {
  const r = mountWith()
  assert.equal(collectByClass(r.container, "wb-capture-backdrop").length, 1)
  assert.equal(collectByClass(r.container, "wb-capture-panel").length, 1)
  assert.equal(collectByClass(r.container, "wb-capture-handle").length, 1)
  assert.equal(collectByClass(r.container, "wb-capture-title").length, 1)
  assert.equal(collectByClass(r.container, "wb-capture-option").length, 3)
  assert.equal(collectByClass(r.container, "wb-capture-symbol").length, 3)
  assert.equal(collectByClass(r.container, "wb-capture-cancel").length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("快速捕获") >= 0)
  assert.ok(texts.indexOf("待办") >= 0 && texts.indexOf("闪念") >= 0 && texts.indexOf("笔记") >= 0)
})

test("选待办：showModal 收集文本后 core.submit 分发，onChanged + 关闭回调触发", function () {
  const r = mountWith()
  findByType(r.container, "todo").fire("click", {})
  platform.__testClickModal(true, "  买咖啡  ")
  return Promise.resolve().then(function () {
    assert.deepEqual(r.calls[0], { type: "todo", text: "买咖啡" })
    assert.ok(r.calls.some(function (c) { return c.type === "changed" }))
    assert.ok(r.calls.some(function (c) { return c.type === "closed" }))
  })
})

test("选闪念：分发到 insight", function () {
  const r = mountWith()
  findByType(r.container, "insight").fire("click", {})
  platform.__testClickModal(true, "一个想法")
  return Promise.resolve().then(function () {
    assert.deepEqual(r.calls[0], { type: "insight", text: "一个想法" })
  })
})

test("取消输入或空文本都不分发", function () {
  const r = mountWith()
  findByType(r.container, "todo").fire("click", {})
  platform.__testClickModal(false)
  return Promise.resolve().then(function () {
    assert.equal(r.calls.length, 0, "取消不分发")
    findByType(r.container, "insight").fire("click", {})
    platform.__testClickModal(true, "  ")
    return Promise.resolve().then(function () {
      assert.equal(r.calls.length, 0, "空文本不分发")
    })
  })
})

test("选笔记：不写数据，仍触发关闭回调（页面自己打开编辑器）", function () {
  const r = mountWith()
  findByType(r.container, "note").fire("click", {})
  assert.equal(r.calls.length, 1, "note 不分发写操作")
  assert.equal(r.calls[0].type, "closed")
})

test("取消按钮触发关闭；unmount 后 destroy 清空容器", function () {
  const r = mountWith()
  findByText(r.container, "取消").fire("click", {})
  assert.deepEqual(r.calls, [{ type: "closed" }])
  assert.equal(r.container.children.length, 0)
})

test("handle.submit(type, text) 可绕过弹层直接分发（供页面调用）", function () {
  const r = mountWith()
  r.handle.submit("todo", "直接写入")
  assert.deepEqual(r.calls[0], { type: "todo", text: "直接写入" })
})

/** 收集子树里的文本 */
function collectText (node) {
  const out = []
  function walk (n) {
    if (n._text) out.push(String(n._text))
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

/** 按精确 class token 深度收集节点 */
function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (String(n.className || "").split(/\s+/).indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

/** 按 data-type 精确查找选项按钮 */
function findByType (node, type) {
  function walk (n) {
    if (n.attributes && n.attributes["data-type"] === type) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

/** 按文本精确查找节点 */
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
