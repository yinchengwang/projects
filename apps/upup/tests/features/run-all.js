"use strict"
/**
 * run-all.js —— 一键跑功能类测试
 *
 * 用法：cd apps/upup && node tests/features/run-all.js
 * 自动发现 tests/features/*.test.js，新增套件只需放文件。
 */

const fs = require("node:fs")
const path = require("node:path")
const { execFileSync } = require("node:child_process")

const DIR = __dirname
const ROOT = path.resolve(DIR, "..", "..")

const suites = fs.readdirSync(DIR).filter(function (f) { return /\.test\.js$/.test(f) })

if (suites.length === 0) {
  console.error("没有找到任何功能类测试套件（tests/features/*.test.js）")
  process.exitCode = 1
} else {
  let failed = 0
  suites.forEach(function (file) {
    process.stdout.write("\n▶ " + file + "\n")
    try {
      const out = execFileSync(process.execPath, [path.join(DIR, file)], { cwd: ROOT, encoding: "utf8" })
      console.log(out.trim().split("\n").slice(-5).join("\n"))
    } catch (e) {
      failed += 1
      console.log(((e.stdout || "") + (e.stderr || "")).trim().split("\n").slice(-20).join("\n"))
    }
  })
  console.log("\n" + (suites.length - failed) + " / " + suites.length + " 功能类套件通过")
  process.exitCode = failed === 0 ? 0 : 1
}
