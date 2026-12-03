"use strict"
/** study/session 功能类测试：browser 通过 opts 注入 ui/api，不 require client/ */
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const studyUI = require("../../client/study/ui.js")

const PAYLOAD = {
  "/study/api/session": {
    session: { id: "s1", total: 2, tracks: "algorithm" },
    queue: [
      { unit_id: "u1", seq: 1, state: "current", title: "第一题", track: "algorithm" },
    ],
  },
  "/study/api/settings": { session: { default_count: 3 }, tracks: [] },
}

function fakeApi (payload) {
  const calls = []
  return {
    calls: calls,
    getJson: function (path) {
      calls.push(path)
      return Promise.resolve((payload || {})[path] || {})
    },
    postJson: function (path, body) {
      calls.push({ path: path, body: body })
      return Promise.resolve({ ok: true })
    },
  }
}

function collectText (node) {
  const out = []
  function walk (n) {
    if (n._text) out.push(String(n._text))
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out.join(" ")
}

function findByClass (node, cls) {
  function walk (n) {
    if (n.className && n.className.split(/\s+/).indexOf(cls) !== -1) return n
    for (const c of (n.children || [])) {
      const found = walk(c)
      if (found) return found
    }
    return null
  }
  return walk(node)
}

function mountSession (payload, extra) {
  const api = fakeApi(payload)
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/study/session")
  const handle = bridge.mount(container, Object.assign({
    api: api, ui: studyUI, Core: harness.loadCore("shared/features/study/session"),
  }, extra || {}))
  return { api: api, container: container, handle: handle }
}

/** 挂载后先 load() 才有队列数据（core 是异步数据核） */
async function mounted (payload, extra) {
  const r = mountSession(payload, extra)
  await r.handle.load()
  return r
}

test("mount 渲染页头，load 后渲染队列，注入的 ui 生效", async function () {
  const r = await mounted(PAYLOAD)
  const text = collectText(r.container)
  assert.ok(text.indexOf("本次学习") !== -1)
  assert.ok(findByClass(r.container, "queue-current"), "当前队列行要有 queue-current")
  assert.ok(text.indexOf("第一题") !== -1)
  assert.ok(findByClass(r.container, "panel"))
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
})

test("点击「完成这个」打到真实的 submit 端点", async function () {
  const r = await mounted(PAYLOAD)
  const btn = findByClass(r.container, "queue-action")
  assert.ok(btn)
  btn.fire("click")
  await new Promise(function (resolve) { setTimeout(resolve, 0) })
  const submit = r.api.calls.filter(function (c) {
    return c && c.path === "/study/api/session/submit"
  })
  assert.equal(submit.length, 1)
  assert.deepEqual(submit[0].body, { unit_id: "u1" })
})

test("onChanged 在动作后收到视图模型", async function () {
  let seen = null
  const r = await mounted(PAYLOAD, { onChanged: function (vm) { seen = vm } })
  const btn = findByClass(r.container, "queue-action")
  btn.fire("click")
  await new Promise(function (resolve) { setTimeout(resolve, 0) })
  assert.ok(seen)
  assert.equal(seen.queueLength, 1)
})

test("未注入 ui/api 时明确报错", function () {
  const bridge = harness.loadBrowser("shared/features/study/session")
  const container = global.document.createElement("div")
  assert.throws(function () { bridge.mount(container, { ui: studyUI }) }, /需要注入 api/)
  assert.throws(function () { bridge.mount(container, { api: fakeApi({}) }) }, /需要注入 ui/)
})
