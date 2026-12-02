"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

const FULL = {
  theme: "auto",
  primaryColor: "sky",
  enableHaptics: true,
  profile: { nickname: "DevBencHer", role: "全栈工程师", bio: "bio", motto: "motto" }
}

function mountWith (initial, opts) {
  const store = fakes.createFakeObjectStore(initial)
  const bridge = harness.loadBrowser("shared/features/settings")
  dom.install()
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染个人资料与外观偏好（class 逐字沿用 profile 页面）", function () {
  const r = mountWith(FULL)
  assert.equal(collectByClass(r.container, "wb-profile-avatar").length, 1)
  assert.equal(collectByClass(r.container, "wb-profile-name").length, 1)
  assert.equal(collectByClass(r.container, "wb-choice").length, 3)
  assert.equal(collectByClass(r.container, "wb-color").length, 5)
  assert.equal(collectByClass(r.container, "wb-choice is-active").length, 1, "跟随系统为当前主题")
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("DevBencHer") >= 0)
  assert.ok(texts.indexOf("主题模式") >= 0)
})

test("点击深色主题按钮：store 更新，DOM active 切换并触发 onChanged", function () {
  let changed = 0
  const r = mountWith(FULL, { onChanged: function () { changed++ } })
  const btns = collectByClass(r.container, "wb-choice")
  btns[1].fire("click", {})
  assert.equal(r.store.get().theme, "dark")
  assert.equal(findByClass(r.container, "wb-choice is-active").textContent, "深色")
  assert.equal(changed, 1)
})

test("点击主色按钮：store.primaryColor 更新，active 切换", function () {
  const r = mountWith(FULL)
  collectByClass(r.container, "wb-color")[1].fire("click", {})
  assert.equal(r.store.get().primaryColor, "violet")
  assert.equal(findByClass(r.container, "wb-color is-active").textContent, "靛紫")
})

test("编辑资料并保存：store.profile 合并写入，DOM 名字同步", function () {
  const r = mountWith(FULL)
  findByText(r.container, "编辑资料").fire("click", {})
  const inputs = collectByClass(r.container, "wb-input")
  inputs[0].value = "新昵称"
  findByText(r.container, "保存").fire("click", {})
  assert.equal(r.store.get().profile.nickname, "新昵称")
  assert.equal(findByClass(r.container, "wb-profile-name").textContent, "新昵称")
})

test("unmount 后容器清空，refresh 不再重绘", function () {
  const r = mountWith(FULL)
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

/** 按精确 class 字符串匹配（含多 token，如 "wb-choice is-active"） */
function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    const tokens = String(n.className || "").split(/\s+/)
    const wanted = cls.split(/\s+/)
    if (wanted.every(function (w) { return tokens.indexOf(w) >= 0 })) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

function findByClass (node, cls) {
  const list = collectByClass(node, cls)
  return list.length ? list[0] : null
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
