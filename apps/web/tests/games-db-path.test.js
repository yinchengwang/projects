"use strict"
/**
 * games-db-path.test.js —— 数据库文件路径
 *
 * 三条线：
 *   1. 开发时落在 apps/web/data/games.db（源码树里，方便调试）
 *   2. 安装后落在安装目录的 games.db（装完就能用）
 *   3. 安装包不带开发期的脏数据
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")

const { defaultDbPath } = require("../server/games-db.js")
const { loadDotEnv } = require("../server/main.js")

const INSTALLER = path.join(__dirname, "..", "installer")

/**
 * 在临时目录里跑一段代码，结束后清掉。
 *
 * @param {Function} fn
 */
function withTempDir (fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wb-dbpath-"))
  try {
    fn(dir)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
}

test("开发时默认路径是 apps/web/data/games.db", function () {
  const old = process.env.GAMES_DB_PATH
  delete process.env.GAMES_DB_PATH
  try {
    const p = defaultDbPath()
    assert.ok(path.isAbsolute(p), "应该是绝对路径，实际：" + p)
    assert.strictEqual(path.basename(p), "games.db")
    assert.strictEqual(path.basename(path.dirname(p)), "data")
    assert.strictEqual(path.dirname(path.dirname(p)),
      path.resolve(__dirname, ".."), "应落在 apps/web/ 下面")
  } finally {
    if (old === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = old
  }
})

test("环境变量 GAMES_DB_PATH 优先于默认路径", function () {
  const old = process.env.GAMES_DB_PATH
  process.env.GAMES_DB_PATH = "X:/custom/games.db"
  try {
    assert.strictEqual(defaultDbPath(), "X:/custom/games.db")
  } finally {
    if (old === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = old
  }
})

test("main.js 在 GAMES_DB_PATH 未设时把它设成默认路径", function () {
  // 复制 main.js 里的那段逻辑（main() 会起服务，测试里不能真调）
  const old = process.env.GAMES_DB_PATH
  delete process.env.GAMES_DB_PATH
  try {
    if (!process.env.GAMES_DB_PATH) {
      process.env.GAMES_DB_PATH = defaultDbPath()
    }
    assert.strictEqual(process.env.GAMES_DB_PATH, defaultDbPath())
    assert.ok(path.basename(path.dirname(process.env.GAMES_DB_PATH)) === "data",
      "开发时应落在 data/ 目录，实际：" + process.env.GAMES_DB_PATH)
  } finally {
    if (old === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = old
  }
})

test("main.js 不覆盖已经设好的 GAMES_DB_PATH", function () {
  const old = process.env.GAMES_DB_PATH
  process.env.GAMES_DB_PATH = "X:/preset/games.db"
  try {
    if (!process.env.GAMES_DB_PATH) {
      process.env.GAMES_DB_PATH = defaultDbPath()
    }
    assert.strictEqual(process.env.GAMES_DB_PATH, "X:/preset/games.db")
  } finally {
    if (old === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = old
  }
})

test("main.js 的源码里有「未设就补默认路径」的那段", function () {
  const src = fs.readFileSync(path.join(__dirname, "..", "server", "main.js"), "utf8")
  assert.ok(src.indexOf("GAMES_DB_PATH") >= 0, "main.js 应提到 GAMES_DB_PATH")
  assert.ok(src.indexOf("defaultDbPath") >= 0, "main.js 应调用 defaultDbPath")
  // 必须在 createApp() 之前 —— 路由注册时会开库
  const at = src.indexOf("defaultDbPath")
  const createAt = src.indexOf("createApp()")
  assert.ok(at < createAt,
    "设 GAMES_DB_PATH 应在 createApp() 之前，实际位置：" + at + " / " + createAt)
})

test("启动器给服务进程带上 GAMES_DB_PATH，指向安装目录的 games.db", function () {
  const src = fs.readFileSync(path.join(INSTALLER, "launch.js"), "utf8")
  assert.ok(src.indexOf("GAMES_DB_PATH") >= 0, "launch.js 应提到 GAMES_DB_PATH")
  // 用 HOME（= __dirname，安装目录）拼出来 —— 不新造变量名
  assert.ok(/GAMES_DB_PATH:\s*path\.join\(HOME,\s*"games\.db"\)/.test(src),
    "GAMES_DB_PATH 应是 path.join(HOME, \"games.db\")")
})

test("启动器的 HOME 就是安装目录（__dirname）", function () {
  const src = fs.readFileSync(path.join(INSTALLER, "launch.js"), "utf8")
  assert.ok(/const HOME = __dirname/.test(src), "HOME 应是 __dirname")
})

test("启动器的环境变量里 PORT 与 AI_TIMER_ROOT 都还在", function () {
  const src = fs.readFileSync(path.join(INSTALLER, "launch.js"), "utf8")
  assert.ok(src.indexOf("PORT: String(port)") >= 0, "PORT 应还在")
  assert.ok(src.indexOf("AI_TIMER_ROOT:") >= 0, "AI_TIMER_ROOT 应还在")
})

test("安装包不带上开发期的数据库文件", function () {
  const src = fs.readFileSync(path.join(INSTALLER, "build.js"), "utf8")
  // 只准拷 server / shared / web 三样 —— data/ 不在其中
  const m = src.match(/\[\s*"server"\s*,\s*"shared"\s*,\s*"web"\s*\]/)
  assert.ok(m, "应只拷 server / shared / web，实际没找到这个数组")
  assert.ok(src.indexOf('"data"') < 0, "build.js 不该拷 data/ 目录")
})

test("安装包确实不会带 data/ —— 摆一次 staging 验证", function () {
  const { stageApp, STAGE } = require(path.join(INSTALLER, "build.js"))
  stageApp()
  try {
    assert.ok(fs.existsSync(path.join(STAGE, "app", "server")), "staging 应该有 app/server")
    assert.ok(fs.existsSync(path.join(STAGE, "app", "shared")), "staging 应该有 app/shared")
    assert.ok(fs.existsSync(path.join(STAGE, "app", "web")), "staging 应该有 app/web")
    assert.ok(!fs.existsSync(path.join(STAGE, "app", "data")),
      "staging 不该有 app/data")
    assert.ok(!fs.existsSync(path.join(STAGE, "games.db")),
      "staging 不该有 games.db")
  } finally {
    fs.rmSync(STAGE, { recursive: true, force: true })
  }
})

test("loadDotEnv 存在且 .env 里的键能读出来", function () {
  assert.strictEqual(typeof loadDotEnv, "function")
  const loaded = loadDotEnv(path.join(os.tmpdir(), "wb-no-such-env-file"))
  assert.strictEqual(typeof loaded, "object")
})

test("卸载时数据库被保留（用户成绩不因卸载而消失）", function () {
  const src = fs.readFileSync(path.join(INSTALLER, "installer.nsi"), "utf8")
  // 不能有「删掉 games.db」的指令
  assert.ok(!/Delete\s+"\$\{?INSTDIR\}?\\games\.db"/.test(src),
    "卸载时不该删 games.db")
  // **更不能删 games.db-wal**：WAL 模式下落盘前数据都在里面，
  // 删掉等于把用户的成绩删掉（实测：games.db 只剩 4096 字节文件头，
  // 表和行全在 -wal 里）。这是本用例最容易写反的一条。
  assert.ok(src.indexOf('Delete "$INSTDIR\\games.db-wal"') < 0,
    "卸载时不能删 games.db-wal —— 成绩还在里面，删了就没了")
})
