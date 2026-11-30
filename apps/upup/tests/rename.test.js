"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")

test("首页与安装包使用 upup 名称", () => {
  const root = path.resolve(__dirname, "..")
  const html = fs.readFileSync(path.join(root, "client", "index.html"), "utf8")
  assert.ok(html.indexOf("<title>upup</title>") >= 0)
  assert.ok(html.indexOf('<h1 class="app-title">upup</h1>') >= 0)
  assert.ok(html.indexOf('href="/study/"') >= 0)
  assert.ok(html.indexOf('href="/wiki/"') >= 0)
  const build = fs.readFileSync(path.join(root, "installer", "build.js"), "utf8")
  assert.ok(build.indexOf('APP_NAME = "upup"') >= 0)
})

test("前端不再有裸 /api 绝对路径", () => {
  const root = path.resolve(__dirname, "..")
  for (const dir of ["client/study", "client/wiki"]) {
    for (const file of fs.readdirSync(path.join(root, dir)).filter(f => f.endsWith(".js"))) {
      const text = fs.readFileSync(path.join(root, dir, file), "utf8")
      assert.ok(!/["']\/api\//.test(text), dir + "/" + file + " 仍含裸 /api 路径")
    }
  }
})
