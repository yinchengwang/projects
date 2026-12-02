"use strict"
/**
 * architecture-guard.test.js —— 功能类架构护栏
 *
 * 两条规则（见计划 Global Constraints 的口径说明）：
 *   1. 文本：browser.js 不得 require client/；core.js 自身不得出现 DOM 字样（只看代码，不看注释）
 *   2. 行为：删除 DOM 全局后 core.js 仍能 require 成功，并导出 create()
 *
 * 另有一条成对完整性检查（放在文件最后）：每个功能目录的 core.js 与 browser.js 必须成对存在。
 */

const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const childProcess = require("node:child_process")

const harness = require("./helpers/feature-harness.js")

const DOM_WORDS = /document\.|window\.|localStorage|indexedDB|requestAnimationFrame|getBoundingClientRect/

/**
 * 剥掉源码里的行注释与块注释，避免注释文字被 DOM 正则误判。
 * @param {string} src
 * @returns {string}
 */
function stripComments (src) {
  return src.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/[^\n]*/g, "")
}

test("browser.js 不得 require client/ 下任何文件", function () {
  harness.listFeatures().forEach(function (feature) {
    const file = path.join(harness.FEATURES_ROOT, feature, "browser.js")
    // browser.js 与 core.js 的成对关系由文件末尾的独立用例把关，这里只跳过尚未写完的功能
    if (!fs.existsSync(file)) return
    const src = fs.readFileSync(file, "utf8")
    assert.ok(!/require\([^)]*client\//.test(src), feature + "/browser.js 引用了 client/")
  })
})

test("core.js 自身源码不含 DOM 字样", function () {
  harness.listFeatures().forEach(function (feature) {
    const file = path.join(harness.FEATURES_ROOT, feature, "core.js")
    const src = fs.readFileSync(file, "utf8")
    assert.ok(!DOM_WORDS.test(stripComments(src)), feature + "/core.js 含 DOM 依赖")
  })
})

/**
 * 只要求「无 DOM 环境可 require 成功」，不调用 create()。
 *
 * 理由：真实使用场景一定会注入依赖（如 game2048 的 engine/adapter、study/session 的 api），
 * 所以 create({}) 必然抛错，与本护栏的意图无关；DOM 依赖的风险发生在模块加载期（顶层
 * require 链），这一层才是本护栏要测的。create() 的具体行为由每个功能自己的 core 测试覆盖。
 */
test("core.js 在无 DOM 环境可加载并导出 create()", function () {
  const features = harness.listFeatures()
  features.forEach(function (feature) {
    const code = [
      "delete globalThis.document; delete globalThis.window; delete globalThis.localStorage;",
      "delete globalThis.indexedDB;",
      "const core = require(" + JSON.stringify(
        path.join(harness.FEATURES_ROOT, feature, "core.js")).replace(/\\/g, "/") + ");",
      "if (typeof core.create !== \"function\") throw new Error(\"core.js 未导出 create()\");",
      "console.log('ok');"
    ].join("\n")
    const result = childProcess.spawnSync(process.execPath, ["-e", code], { encoding: "utf8" })
    assert.equal(result.status, 0, feature + "/core.js 无 DOM 加载失败：" + (result.stderr || ""))
  })
})

/**
 * 成对完整性：core.js 与 browser.js 必须一起存在。
 *
 * 有意放在文件最后——Task 2 这类「先写 core.js、后写 browser.js」的中间状态必然让它变红，
 * 这正是它要说的话（「还没写完」）；放在最后可以让单功能的中间验证先看到其余三条的结论。
 */
test("每个功能目录必须成对存在 core.js 与 browser.js（成对完整性）", function () {
  // 数组先提成变量：本文件按 standard 风格不写分号，行首的 [ 会被解析成上一行的下标访问
  const required = ["core.js", "browser.js"]
  harness.listFeatures().forEach(function (feature) {
    const dir = path.join(harness.FEATURES_ROOT, feature)
    required.forEach(function (name) {
      assert.ok(fs.existsSync(path.join(dir, name)), feature + " 缺少 " + name + "（core 与 browser 必须成对）")
    })
  })
})
