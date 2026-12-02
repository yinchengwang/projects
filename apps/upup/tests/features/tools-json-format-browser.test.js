"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")

function mountTools (feature) {
  const bridge = harness.loadBrowser("shared/features/tools/" + feature)
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, {})
  return { handle: handle, container: container }
}

test("mount 渲染工具面板：输入框、运行按钮与输出区", function () {
  const r = mountTools("json-format")
  assert.equal(collectByClass(r.container, "wb-tools").length, 1)
  assert.equal(collectByClass(r.container, "wb-tool-panel").length, 1)
  assert.equal(collectByClass(r.container, "wb-textarea").length, 1)
  assert.equal(collectByClass(r.container, "wb-output").length, 1)
  assert.ok(findByAction(r.container, "run"), "应有运行按钮")
  assert.ok(collectText(r.container).indexOf("运行") >= 0)
})

test("输入合法 JSON 后点击运行，输出区显示格式化结果", function () {
  const r = mountTools("json-format")
  findByClass(r.container, "wb-textarea").value = '{"a":1,"b":[2,3]}'
  findByAction(r.container, "run").fire("click", {})
  const text = findByClass(r.container, "wb-output").textContent
  assert.ok(text.indexOf('\n  "a"') >= 0, "输出应是 2 空格缩进")
  assert.equal(r.handle.core.run('{"a":1}').output, '{\n  "a": 1\n}', "core 可用")
})

test("输入非法 JSON 后运行，输出区显示错误", function () {
  const r = mountTools("json-format")
  findByClass(r.container, "wb-textarea").value = "{bad}"
  findByAction(r.container, "run").fire("click", {})
  const text = findByClass(r.container, "wb-output").textContent
  assert.ok(text.length > 0, "应显示错误提示")
})

test("unmount 后容器清空，refresh 不再重绘", function () {
  const r = mountTools("json-format")
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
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

function findByClass (node, cls) {
  const list = collectByClass(node, cls)
  return list.length ? list[0] : null
}

/** 按 data-action 精确查找节点 */
function findByAction (node, action) {
  function walk (n) {
    if (n.attributes && n.attributes["data-action"] === action) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}
