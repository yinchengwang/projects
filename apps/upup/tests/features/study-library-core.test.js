"use strict"
/** study/library 功能类测试：列表筛选与分页参数 */
const test = require("node:test")
const assert = require("node:assert/strict")

const harness = require("./helpers/feature-harness.js")

function fakeApi (payload) {
  const calls = []
  return {
    calls: calls,
    getJson: function (path) {
      calls.push(path)
      return Promise.resolve(payload || {})
    },
  }
}

const PAYLOAD = {
  total: 3,
  items: [
    { id: "db:mvcc", title: "MVCC", track: "database", kind: "card", status: "verified", difficulty: "medium", topics: ["事务"] },
    { id: "algo:lc-1", title: "两数之和", track: "algorithm", kind: "problem", status: "todo", difficulty: "easy" },
    { id: "ai:cnn", title: "CNN", track: "ai", kind: "card", status: "draft" },
  ],
}

test("buildLibraryView 算各轨数量、总数与中文标签", function () {
  const view = harness.loadCore("shared/features/study/library").buildLibraryView(PAYLOAD, { track: "", q: "" })
  assert.equal(view.total, 3)
  assert.equal(view.count, 3)
  assert.deepEqual(view.trackCounts, { algorithm: 1, database: 1, ai: 1 })
  assert.equal(view.rows[0].trackLabel, "数据库")
  assert.equal(view.rows[0].statusLabel, "已验证")
  assert.equal(view.rows[1].kindLabel, "算法题")
  assert.equal(view.rows[1].href, "#/unit/algo:lc-1")
})

test("filter 原样带出，不二次过滤；空库给中文提示", function () {
  const core = harness.loadCore("shared/features/study/library")
  const view = core.buildLibraryView(PAYLOAD, { track: "database", q: "mvcc" })
  assert.deepEqual(view.filter, { track: "database", q: "mvcc" })
  assert.equal(view.hasFilter, true)
  assert.equal(view.count, 3)
  const empty = core.buildLibraryView({ items: [] }, { track: "", q: "" })
  assert.equal(empty.isEmpty, true)
  assert.ok(empty.emptyHint.indexOf("供给") !== -1)
})

test("load 把筛选条件原样拼到 /study/api/units 查询串", async function () {
  const api = fakeApi(PAYLOAD)
  const core = harness.loadCore("shared/features/study/library").create({ api: api })
  core.setFilter({ track: "database", q: "mvcc 事务" })
  const vm = await core.load()
  assert.equal(api.calls[0], "/study/api/units?track=database&q=mvcc%20%E4%BA%8B%E5%8A%A1")
  assert.equal(vm.count, 3)
  assert.equal(vm.error, "")
})

test("core.create() 不依赖 DOM，缺 api 时明确报错", function () {
  const create = harness.loadCore("shared/features/study/library").create
  const core = create({ api: fakeApi({}) })
  assert.equal(typeof core.view(), "object")
  assert.throws(function () { create({}) }, /需要注入 api/)
})

test("load 失败写 error 不抛出", async function () {
  const core = harness.loadCore("shared/features/study/library").create({
    api: { getJson: function () { return Promise.reject(new Error("服务不可用")) } },
  })
  const vm = await core.load()
  assert.equal(vm.error, "服务不可用")
})
