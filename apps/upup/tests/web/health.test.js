"use strict"
/**
 * health.test.js —— 组合健康检查（study 同进程 / wiki 内部子进程）
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { checkBackends, checkRuntime } = require("../../server/health.js")

test("checkBackends：study 恒在线，wiki 状态来自传入的 wikiState", async function () {
  const r = await checkBackends({ ready: true, error: null })
  assert.strictEqual(r.study.ok, true)
  assert.strictEqual(r.study.url, "/study/")
  assert.strictEqual(r.wiki.ok, true)
  assert.strictEqual(r.wiki.url, "/wiki/")
})

test("checkBackends：wiki 未就绪时透传错误文案", async function () {
  const r = await checkBackends({ ready: false, error: "Wiki 服务未在 15 秒内就绪" })
  assert.strictEqual(r.wiki.ok, false)
  assert.strictEqual(r.wiki.error, "Wiki 服务未在 15 秒内就绪")
})

test("checkBackends：未传 wikiState 时给出默认未启动状态", async function () {
  const r = await checkBackends()
  assert.strictEqual(r.wiki.ok, false)
  assert.strictEqual(r.wiki.error, "未启动")
})

test("checkRuntime：返回版本、数据目录、可写性与 wiki/study 状态", async function () {
  const config = { dataDir: path.resolve(__dirname, "..", "..", "data") }
  const r = await checkRuntime(config, { ready: true, error: null })
  assert.strictEqual(r.version, "1.0.0")
  assert.strictEqual(r.dataDir, config.dataDir)
  assert.strictEqual(r.dataWritable, true)
  assert.strictEqual(r.wiki.ok, true)
  assert.strictEqual(r.study.ok, true)
})

test("checkRuntime：数据目录不存在时 dataWritable=false", async function () {
  const config = { dataDir: path.join(__dirname, "no-such-dir-" + Date.now()) }
  const r = await checkRuntime(config, undefined)
  assert.strictEqual(r.dataWritable, false)
  assert.strictEqual(r.wiki.ok, false)
})

test("checkRuntime：真实可写目录 dataWritable=true 且不残留探针文件", async function () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-health-"))
  try {
    const r = await checkRuntime({ dataDir: dir }, undefined)
    assert.strictEqual(r.dataWritable, true)
    const leftovers = fs.readdirSync(dir).filter(function (name) {
      return name.indexOf(".upup-write-probe-") === 0
    })
    assert.deepStrictEqual(leftovers, [], "探针文件必须清理干净")
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test("checkRuntime：不可写目录 dataWritable=false（Windows 只读位不可靠则跳过）", async function (t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-health-ro-"))
  try {
    fs.chmodSync(dir, 0o500)
    if (process.platform !== "win32") {
      const r = await checkRuntime({ dataDir: dir }, undefined)
      assert.strictEqual(r.dataWritable, false)
    } else {
      // Windows 下 chmod 只读位语义不同：以「路径是文件而非目录」模拟写入失败。
      const filePath = path.join(dir, "not-a-dir")
      fs.writeFileSync(filePath, "x")
      const r = await checkRuntime({ dataDir: filePath }, undefined)
      assert.strictEqual(r.dataWritable, false)
    }
  } finally {
    fs.chmodSync(dir, 0o700)
    fs.rmSync(dir, { recursive: true, force: true })
  }
})
