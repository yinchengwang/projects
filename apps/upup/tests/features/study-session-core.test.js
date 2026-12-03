"use strict"
/** study/session 功能类测试：core（异步数据核）+ browser（注入 ui/api） */
const test = require("node:test")
const assert = require("node:assert/strict")

const harness = require("./helpers/feature-harness.js")

/** 假 api：只实现 session 需要的端点 */
function fakeApi (payload) {
  const calls = []
  return {
    calls: calls,
    getJson: function (path) {
      calls.push({ path: path })
      return Promise.resolve(payload[path] || {})
    },
    postJson: function (path, body) {
      calls.push({ path: path, body: body })
      return Promise.resolve({ ok: true, path: path, body: body })
    },
  }
}

const SESSION_PAYLOAD = {
  session: { id: "s1", total: 5, done_count: 1, tracks: ["algorithm", "database"] },
  queue: [
    { unit_id: "u1", seq: 1, state: "done", title: "第一题", track: "algorithm" },
    { unit_id: "u2", seq: 2, state: "current", title: "第二题", track: "database" },
  ],
  warnings: ["候选池偏小"],
}
const SETTINGS_PAYLOAD = {
  session: { default_count: 3 },
  tracks: [{ code: "algorithm", unit_count: 8 }, { code: "database", unit_count: 6 }],
}
const PAYLOAD = {
  "/study/api/session": SESSION_PAYLOAD,
  "/study/api/settings": SETTINGS_PAYLOAD,
}

test("view() 返回当前会话、队列长度与派生统计", async function () {
  const core = harness.loadCore("shared/features/study/session").create({ api: fakeApi(PAYLOAD) })
  assert.equal(typeof core.view, "function")
  const vm = await core.load()
  assert.equal(vm.session.id, "s1")
  assert.equal(vm.queueLength, 2)
  assert.deepEqual(vm.summary, { total: 2, done: 1, current: 1, left: 1 })
  assert.equal(vm.status, "active")
  assert.equal(vm.defaultCount, 3)
  assert.equal(vm.totalUnits, 14)
  assert.deepEqual(vm.warnings, ["候选池偏小"])
})

test("core.create() 不依赖 DOM（可在无 document 环境构造）", function () {
  const core = harness.loadCore("shared/features/study/session").create({ api: fakeApi({}) })
  assert.equal(typeof core.state, "object")
  assert.ok(core.view())
  assert.throws(function () { harness.loadCore("shared/features/study/session").create({}) },
    /需要注入 api/)
})

test("start/submit/pause 调真实端点并在 load 后刷新视图", async function () {
  const api = fakeApi(PAYLOAD)
  const core = harness.loadCore("shared/features/study/session").create({ api: api })
  await core.start(5)
  assert.deepEqual(api.calls[0], { path: "/study/api/session/start", body: { n: 5 } })
  await core.submit("u2")
  assert.deepEqual(api.calls[3], { path: "/study/api/session/submit", body: { unit_id: "u2" } })
  await core.pause()
  assert.deepEqual(api.calls[6], { path: "/study/api/session/pause", body: {} })
  assert.equal(core.view().queueLength, 2)
})

test("start 的 warnings 被带到下一屏，load 失败写 error 不抛出", async function () {
  const api = fakeApi(PAYLOAD)
  const oldPost = api.postJson
  api.postJson = function (path, body) {
    if (path.indexOf("/start") !== -1) {
      return Promise.resolve({ warnings: ["没有可学的单元，建议去供给补内容"] })
    }
    return oldPost(path, body)
  }
  const core = harness.loadCore("shared/features/study/session").create({ api: api })
  const vm = await core.start(3)
  assert.deepEqual(vm.warnings, ["候选池偏小", "没有可学的单元，建议去供给补内容"])

  const broken = harness.loadCore("shared/features/study/session").create({
    api: {
      getJson: function () { return Promise.reject(new Error("断网了")) },
      postJson: function () {},
    },
  })
  const failed = await broken.load()
  assert.equal(failed.error, "断网了")
})

test("view() 返回浅拷贝：改 vm.session/settings 不污染内部状态", async function () {
  const core = harness.loadCore("shared/features/study/session").create({ api: fakeApi(PAYLOAD) })
  const vm = await core.load()
  vm.session.total = 999
  vm.settings.session.default_count = 99
  vm.settings.tracks[0].unit_count = 99
  const again = core.view()
  assert.equal(again.session.total, 5, "session 必须是副本")
  assert.equal(again.settings.session.default_count, 3, "settings 必须是副本")
  assert.equal(again.settings.tracks[0].unit_count, 8, "settings.tracks 必须是副本")
})
