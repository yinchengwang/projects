"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { loadConfig, ensureSessionSecret, DEFAULT_WIKI_WAIT_MS, SESSION_SECRET_FILE } = require("../../server/config.js")

test("默认值与端口校验", () => {
  const c = loadConfig({})
  assert.equal(c.host, "127.0.0.1")
  assert.equal(c.port, 5173)
  assert.equal(c.wikiPort, 18000)
  assert.equal(c.wikiWaitMs, DEFAULT_WIKI_WAIT_MS)
  assert.equal(DEFAULT_WIKI_WAIT_MS, 25000)
  assert.equal(c.dataDir, path.resolve(__dirname, "..", "..", "data"))
  assert.equal(c.trustProxy, false)
  assert.equal(typeof c.sessionSecret, "string")
  assert.ok(c.sessionSecret.length > 0)
  assert.throws(() => loadConfig({ PORT: "99999" }), /PORT/)
  assert.throws(() => loadConfig({ PORT: "abc" }), /PORT/)
  assert.throws(() => loadConfig({ UPUP_WIKI_PORT: "0" }), /UPUP_WIKI_PORT/)
  assert.throws(() => loadConfig({ UPUP_WIKI_WAIT_MS: "abc" }), /UPUP_WIKI_WAIT_MS/)
})

test("环境变量覆盖", () => {
  const env = { HOST: "0.0.0.0", PORT: "8080", UPUP_DATA_DIR: "/tmp/x", UPUP_WIKI_PORT: "18999", UPUP_TRUST_PROXY: "1", UPUP_SESSION_SECRET: "s" }
  const snapshot = JSON.parse(JSON.stringify(env))
  const c = loadConfig(env)
  assert.deepStrictEqual(env, snapshot, "loadConfig 不得修改传入的 env 对象")
  assert.equal(c.host, "0.0.0.0")
  assert.equal(c.port, 8080)
  assert.equal(c.dataDir, path.resolve("/tmp/x"))
  assert.equal(c.wikiPort, 18999)
  assert.equal(c.trustProxy, true)
  assert.equal(c.sessionSecret, "s")
})

test("sessionSecret 本地持久化：首次生成、重启复用；环境变量优先且不落盘", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "upup-secret-"))
  const env = { UPUP_DATA_DIR: dir }
  const first = loadConfig(env)
  const saved = ensureSessionSecret(first, env)
  assert.equal(saved, first.sessionSecret)
  const file = path.join(dir, SESSION_SECRET_FILE)
  assert.ok(fs.existsSync(file), "随机 secret 应落盘")
  assert.equal(fs.readFileSync(file, "utf8"), saved)
  if (process.platform !== "win32") {
    assert.equal(fs.statSync(file).mode & 0o777, 0o600, "secret 文件权限应为 600")
  }

  const second = loadConfig(env)
  assert.equal(second.sessionSecret, saved, "重启后应复用同一 secret")
  assert.equal(ensureSessionSecret(second, env), saved)

  const prod = loadConfig({ UPUP_SESSION_SECRET: "env-secret" })
  assert.equal(prod.sessionSecret, "env-secret")
  assert.equal(ensureSessionSecret(prod, { UPUP_SESSION_SECRET: "env-secret" }), "env-secret")
  assert.ok(!fs.existsSync(path.join(path.resolve("/tmp/x"), SESSION_SECRET_FILE)),
    "生产环境变量场景不应额外落盘 secret 文件")
  fs.rmSync(dir, { recursive: true, force: true })
})
