"use strict"
/** study/settings 功能类：core 测试（GET/PUT 与纯函数） */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

const SETTINGS = {
  session: { default_count: 4, min_count: 1, max_count: 10 },
  review: { count_trigger_k: 5 },
  tracks: [
    { code: "algorithm", label: "算法", weight: 0.5, enabled: true, unit_count: 10 },
    { code: "database", label: "数据库", weight: 0.3, enabled: false, unit_count: 8 },
  ],
  env: { python: { ok: true, detail: "3.12" }, numpy: { ok: false, detail: "缺失" } },
}

test("纯函数迁自页面，校验口径一致", function () {
  const m = harness.loadCore("shared/features/study/settings")
  assert.deepEqual(m.normalizeTracks(SETTINGS.tracks).map(function (t) { return t.enabled }), [true, false])
  assert.equal(m.weightSum(SETTINGS.tracks), 0.8)
  const payload = m.buildPayload({
    session_count: 5, count_trigger_k: 3, weights: { algorithm: 0.5 }, enabled: { algorithm: true }, python_cmd: "py -3",
  })
  assert.deepEqual(payload, {
    session_count: 5, count_trigger_k: 3, track_weights: { algorithm: 0.5 },
    track_enabled: { algorithm: true }, python_cmd: "py -3",
  })
  assert.deepEqual(m.validatePayload({ session_count: 0, count_trigger_k: 0 }), [
    "会话长度必须是 1~10 的整数", "次数阈值 K 必须是大于等于 1 的整数",
  ])
  const rows = m.envRows(SETTINGS.env)
  assert.deepEqual(rows.map(function (r) { return r.ok }), [true, false])
})

test("load 从 GET 拉设置并初始化 fields；save 用 PUT 真实端点", async function () {
  const calls = []
  const core = harness.loadCore("shared/features/study/settings").create({
    api: {
      getJson: function (p) { calls.push(p); return Promise.resolve(SETTINGS) },
      putJson: function (p, b) { calls.push({ path: p, body: b }); return Promise.resolve({ ok: true }) },
    },
  })
  const vm = await core.load()
  assert.equal(calls[0], "/study/api/settings")
  assert.equal(vm.fields.session_count, 4)
  assert.equal(vm.fields.count_trigger_k, 5)
  assert.equal(vm.fields.python_cmd, "")
  const saved = await core.save()
  assert.equal(calls[1].path, "/study/api/settings")
  assert.equal(calls[1].body.session_count, 4)
  assert.equal(saved.saved, true)
  assert.ok(saved.status.indexOf("已保存") !== -1)
})

test("校验不过不发 PUT；缺 api 报错", async function () {
  let put = false
  const core = harness.loadCore("shared/features/study/settings").create({
    api: {
      getJson: function () { return Promise.resolve(SETTINGS) },
      putJson: function () { put = true; return Promise.resolve({}) },
    },
  })
  await core.load()
  const vm = await core.save({ session_count: 99, count_trigger_k: 1, weights: {}, enabled: {} })
  assert.equal(put, false)
  assert.ok(vm.status.indexOf("会话长度") !== -1)
  assert.throws(function () {
    harness.loadCore("shared/features/study/settings").create({})
  }, /需要注入 api/)
})

test("view() 返回浅拷贝：改 vm.settings/session/env 不污染内部状态", async function () {
  const core = harness.loadCore("shared/features/study/settings").create({
    api: {
      getJson: function () { return Promise.resolve(SETTINGS) },
      putJson: function () { return Promise.resolve({ ok: true }) },
    },
  })
  const vm = await core.load()
  vm.settings.session.default_count = 99
  vm.session.default_count = 99
  vm.env.python.ok = false
  const again = core.view()
  assert.equal(again.settings.session.default_count, 4, "settings 必须是副本")
  assert.equal(again.session.default_count, 4, "session 必须是副本")
  assert.equal(again.env.python.ok, true, "env 必须是副本")
})
