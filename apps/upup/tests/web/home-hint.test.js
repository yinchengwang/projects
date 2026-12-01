"use strict"
/**
 * home-hint.test.js —— 首页读取并清除登录页留下的提示
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")

const source = fs.readFileSync(path.join(__dirname, "..", "..", "client", "home.js"), "utf8")

test("home.js 读取 upup:login-hint、展示后移除", function () {
  assert.ok(source.indexOf("getItem(\"upup:login-hint\")") >= 0)
  assert.ok(source.indexOf("removeItem(\"upup:login-hint\")") >= 0)
  assert.ok(source.indexOf("textContent = hint") >= 0)
})
