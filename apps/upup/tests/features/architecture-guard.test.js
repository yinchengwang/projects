"use strict"
/**
 * architecture-guard.test.js —— 功能类架构护栏
 *
 * 两条规则（见计划 Global Constraints 的口径说明）：
 *   1. 文本：browser.js 不得 require client/；core.js 自身不得出现 DOM 字样
 *   2. 行为：core.js 在删除 DOM 全局后必须能 require 并调用 create().view()
 */

const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const childProcess = require("node:child_process")

const harness = require("./helpers/feature-harness.js")

const DOM_WORDS = /document\.|window\.|localStorage|indexedDB|requestAnimationFrame|getBoundingClientRect/

test("browser.js 不得 require client/ 下任何文件", function () {
  harness.listFeatures().forEach(function (feature) {
    const file = path.join(harness.FEATURES_ROOT, feature, "browser.js")
    const src = fs.readFileSync(file, "utf8")
    assert.ok(!/require\([^)]*client\//.test(src), feature + "/browser.js 引用了 client/")
  })
})

test("core.js 自身源码不含 DOM 字样", function () {
  harness.listFeatures().forEach(function (feature) {
    const file = path.join(harness.FEATURES_ROOT, feature, "core.js")
    const src = fs.readFileSync(file, "utf8")
    assert.ok(!DOM_WORDS.test(src), feature + "/core.js 含 DOM 依赖")
  })
})

test("core.js 在无 DOM 环境可加载并产出视图模型", function () {
  const features = harness.listFeatures()
  features.forEach(function (feature) {
    const code = [
      "delete globalThis.document; delete globalThis.window; delete globalThis.localStorage;",
      "delete globalThis.indexedDB;",
      "const core = require(" + JSON.stringify(
        path.join(harness.FEATURES_ROOT, feature, "core.js")).replace(/\\/g, "/") + ");",
      "const vm = core.create({}).view();",
      "if (vm === undefined || vm === null) throw new Error('view() 返回空');",
      "console.log('ok');"
    ].join("\n")
    const result = childProcess.spawnSync(process.execPath, ["-e", code], { encoding: "utf8" })
    assert.equal(result.status, 0, feature + "/core.js 无 DOM 加载失败：" + (result.stderr || ""))
  })
})
