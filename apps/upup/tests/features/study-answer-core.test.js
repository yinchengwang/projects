"use strict"
/** study/answer 功能类：core 测试（题库/题目/作答/订正四端点） */
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("describePanel/describeSourceLink/truncate 是纯函数", function () {
  const m = harness.loadCore("shared/features/study/answer")
  const panel = m.describePanel({ verdict: "wrong_answer", passedCases: 1, totalCases: 3, durationMs: 12 })
  assert.equal(panel.tone, "bad")
  assert.equal(panel.rows[0].value, "1 / 3 通过")
  assert.deepEqual(m.describeSourceLink({ url: "http://x" }), { url: "http://x", label: "去原题", kind: "direct" })
  assert.deepEqual(m.describeSourceLink({}), { url: "", label: "暂无链接", kind: "none" })
  assert.ok(m.truncate("abcdef", 3).indexOf("已截断") !== -1)
})

test("loadBank/load/attempt/correct 打真实端点", async function () {
  const calls = []
  const api = {
    getJson: function (path) {
      calls.push(path)
      if (path === "/study/api/bank") return Promise.resolve({ items: [{ id: "lc1" }], total: 1 })
      // 真实单元详情响应：{unit, statement_html, cases}
      return Promise.resolve({
        unit: { id: "lc1", title: "两数之和", kind: "problem" },
        statement_html: "<p>题面</p>",
        cases: { total: 3, sample: [] },
      })
    },
    postJson: function (path, body) { calls.push({ path: path, body: body }); return Promise.resolve({ verdict: "pass", passed: 1, total: 3, durationMs: 5, failed: null }) },
  }
  const core = harness.loadCore("shared/features/study/answer").create({ api: api })
  await core.loadBank()
  const vm = await core.load("lc1")
  assert.equal(vm.bankCount, 1)
  assert.equal(vm.problem.title, "两数之和")
  assert.equal(vm.totalCases, 3)
  assert.deepEqual(calls[1], "/study/api/units/lc1")
  const judged = await core.attempt({ code: "int main(){}", language: "cpp" })
  // 旧 /study/api/attempt 已下线，真实端点是单元判题路由，body 只收 {code, language}
  assert.deepEqual(calls[2], {
    path: "/study/api/units/lc1/judge",
    body: { code: "int main(){}", language: "cpp" },
  })
  // 响应字段从 passed/total/failed 摊平到面板读的 passedCases/totalCases/failedCase
  assert.equal(judged.verdictPanel.rows[0].value, "1 / 3 通过")
  await core.correct("错因")
  assert.deepEqual(calls[3], { path: "/study/api/correction", body: { problemId: "lc1", text: "错因" } })
})

test("缺 api 报错，失败写 error", async function () {
  const create = harness.loadCore("shared/features/study/answer").create
  assert.throws(function () { create({}) }, /需要注入 api/)
  const core = create({ api: { getJson: function () { return Promise.reject(new Error("挂了")) } } })
  assert.equal((await core.load("x")).error, "挂了")
})
