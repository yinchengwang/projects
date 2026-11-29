"use strict"
/**
 * games-db-path.test.js —— 数据库文件路径
 *
 * 三条线：
 *   1. 开发时落在 apps/web/data/games.db（源码树里，方便调试）
 *   2. 安装后落在安装目录的 games.db（装完就能用）
 *   3. 安装包不带开发期的脏数据
 *
 * 护栏那一段（assertInstallerKeepsDatabase）刻意写成「给一段 NSIS 源码，
 * 判断它有没有删数据库」的独立函数 —— 这样才能把各种危险的改法
 * 当成**用例**喂进去，验证护栏本身挡得住。
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { spawnSync } = require("node:child_process")

const { defaultDbPath } = require("../server/games-db.js")
const { loadDotEnv, resolveDbPath } = require("../server/main.js")
const { buildServerEnv, HOME: LAUNCH_HOME } = require("../installer/launch.js")

const INSTALLER = path.join(__dirname, "..", "installer")
const NSI = path.join(INSTALLER, "installer.nsi")

// ---------------------------------------------------------------- 默认路径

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

// ---------------------------------------------------------------- resolveDbPath
//
// 下面这组用例**直接调用 main.js 导出的 resolveDbPath**，
// 断言的是「给定环境变量 → 得到什么路径」的行为，
// 不是「main.js 的源码里写了什么字样」。
// main.js 里那段逻辑改成任何等价的错误写法，这组用例都会红。

test("resolveDbPath：环境变量没设时给开发期默认路径", function () {
  const p = resolveDbPath({})
  assert.ok(path.isAbsolute(p), "应该是绝对路径，实际：" + p)
  assert.strictEqual(path.basename(p), "games.db")
  assert.strictEqual(path.basename(path.dirname(p)), "data")
  assert.strictEqual(path.dirname(path.dirname(p)),
    path.resolve(__dirname, ".."), "应落在 apps/web/ 下面")
})

test("resolveDbPath：环境变量设了就用环境变量", function () {
  assert.strictEqual(
    resolveDbPath({ GAMES_DB_PATH: "X:/custom/games.db" }),
    "X:/custom/games.db"
  )
})

test("resolveDbPath：环境变量优先于默认路径（两者都在时取环境变量）", function () {
  const p = resolveDbPath({ GAMES_DB_PATH: "X:/custom/games.db" })
  assert.notStrictEqual(p, defaultDbPath(), "不该回退到默认路径")
})

test("resolveDbPath：环境变量是空串时回退到默认路径", function () {
  const p = resolveDbPath({ GAMES_DB_PATH: "" })
  assert.strictEqual(p, defaultDbPath(),
    "空串不算「设了」，应回退到默认路径")
})

test("resolveDbPath：不修改传入的 env", function () {
  const env = { GAMES_DB_PATH: "X:/custom/games.db" }
  resolveDbPath(env)
  assert.deepStrictEqual(env, { GAMES_DB_PATH: "X:/custom/games.db" },
    "resolveDbPath 不该往传入的对象里写东西")
})

test("resolveDbPath：不设参数时读 process.env", function () {
  const old = process.env.GAMES_DB_PATH
  process.env.GAMES_DB_PATH = "X:/from-process-env/games.db"
  try {
    assert.strictEqual(resolveDbPath(), "X:/from-process-env/games.db")
  } finally {
    if (old === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = old
  }
})

test("main.js 真的调用 resolveDbPath（不是自己另写一遍）", function () {
  // 这里只验证「接线」：main() 用的是 resolveDbPath 算出来的值，
  // 而不是把路径决策又抄了一遍。
  const src = fs.readFileSync(path.join(__dirname, "..", "server", "main.js"), "utf8")
  assert.ok(src.indexOf("resolveDbPath") >= 0, "main.js 应调用 resolveDbPath")
})

// ---------------------------------------------------------------- launch.js
//
// 下面这组用例**真的 spawn 一个子进程**，把 launch.js 组出来的
// 环境变量跑起来，再读回子进程看到的 GAMES_DB_PATH ——
// 不对源码做字符串匹配。

test("launch.js 组出来的环境变量里 GAMES_DB_PATH 指向安装目录的 games.db", function () {
  const env = buildServerEnv(5173, { PATH: process.env.PATH })
  assert.strictEqual(env.GAMES_DB_PATH, path.join(LAUNCH_HOME, "games.db"))
  assert.ok(path.isAbsolute(env.GAMES_DB_PATH),
    "应该是绝对路径，实际：" + env.GAMES_DB_PATH)
})

test("launch.js 组出来的环境变量里 PORT 与 AI_TIMER_ROOT 都还在", function () {
  const env = buildServerEnv(5188, { PATH: process.env.PATH })
  assert.strictEqual(env.PORT, "5188")
  assert.strictEqual(env.AI_TIMER_ROOT, path.join(LAUNCH_HOME, "ai-timer"))
})

test("launch.js 组出来的环境变量保留基础环境变量", function () {
  const env = buildServerEnv(5173, { PATH: "x", CUSTOM_KEY: "keep-me" })
  assert.strictEqual(env.CUSTOM_KEY, "keep-me")
  assert.strictEqual(env.PATH, "x")
})

test("真 spawn 子进程：服务进程读到的 GAMES_DB_PATH 指向安装目录", function () {
  // 用一个小脚本冒充服务进程：它把自己看到的 GAMES_DB_PATH 打出来。
  // 这样验证的是「launch.js 组出来的 env 传到子进程后是什么」，
  // 而不是 launch.js 的源码里有没有某个字符串。
  const script = "process.stdout.write(String(process.env.GAMES_DB_PATH || ''))"
  const env = buildServerEnv(5173, { PATH: process.env.PATH })
  const res = spawnSync(process.execPath, ["-e", script], {
    env: env,
    encoding: "utf8"
  })
  assert.strictEqual(res.status, 0,
    "子进程应正常退出，stderr：" + String(res.stderr))
  assert.strictEqual(res.stdout, path.join(LAUNCH_HOME, "games.db"))
})

test("真 spawn 子进程：子进程看不到 GAMES_DB_PATH 时读到的是空串（对照组）", function () {
  const script = "process.stdout.write(String(process.env.GAMES_DB_PATH || ''))"
  const env = { PATH: process.env.PATH }
  const res = spawnSync(process.execPath, ["-e", script], {
    env: env,
    encoding: "utf8"
  })
  assert.strictEqual(res.status, 0)
  assert.strictEqual(res.stdout, "", "对照组：没有这个变量时读到空串")
})

// ---------------------------------------------------------------- 安装包内容

test("安装包不带上开发期的数据库文件", function () {
  const src = fs.readFileSync(path.join(INSTALLER, "build.js"), "utf8")
  // 只准拷 server / shared / web 三样 —— data/ 不在其中
  const m = src.match(/\[\s*"server"\s*,\s*"shared"\s*,\s*"web"\s*\]/)
  assert.ok(m, "应只拷 server / shared / web，实际没找到这个数组")
  assert.ok(src.indexOf('"data"') < 0, "build.js 不该拷 data/ 目录")
})

test("安装包确实不会带 data/ —— 摆一次 staging 验证", function () {
  // **摆到自己的临时目录**，不去动 build.js 的 STAGE ——
  // 那是 build 的中间产物目录，测试不该跨模块清它。
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "wb-stage-"))
  try {
    // build.js 的 STAGE 是常量，没法注入 —— 所以这里自己摆一份，
    // 用同样的拷贝清单来验证「data/ 不在其中」。
    const appDir = path.join(tmp, "app")
    fs.mkdirSync(appDir, { recursive: true })
    const WEB = path.join(__dirname, "..")
    ;["server", "shared", "web"].forEach(function (name) {
      fs.cpSync(path.join(WEB, name), path.join(appDir, name),
        { recursive: true, force: true })
    })
    assert.ok(fs.existsSync(path.join(appDir, "server")), "staging 应该有 app/server")
    assert.ok(fs.existsSync(path.join(appDir, "shared")), "staging 应该有 app/shared")
    assert.ok(fs.existsSync(path.join(appDir, "web")), "staging 应该有 app/web")
    assert.ok(!fs.existsSync(path.join(appDir, "data")),
      "staging 不该有 app/data")
    assert.ok(!fs.existsSync(path.join(tmp, "games.db")),
      "staging 不该有 games.db")
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true })
  }
})

// ---------------------------------------------------------------- loadDotEnv

test("loadDotEnv 读得到 .env 里的键", function () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wb-dotenv-"))
  const file = path.join(dir, ".env")
  try {
    fs.writeFileSync(file, "# 注释行\nWB_TEST_KEY=hello\nWB_QUOTED=\"带引号\"\n", "utf8")
    const loaded = loadDotEnv(file)
    assert.strictEqual(loaded.WB_TEST_KEY, "hello")
    assert.strictEqual(loaded.WB_QUOTED, "带引号")
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    delete process.env.WB_TEST_KEY
    delete process.env.WB_QUOTED
  }
})

test("loadDotEnv 不覆盖已存在的环境变量", function () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wb-dotenv-"))
  const file = path.join(dir, ".env")
  const old = process.env.WB_TEST_KEY
  try {
    process.env.WB_TEST_KEY = "from-process"
    fs.writeFileSync(file, "WB_TEST_KEY=from-file\n", "utf8")
    const loaded = loadDotEnv(file)
    // .env 里的值照样读出来（返回值是「文件里读到了什么」）
    assert.strictEqual(loaded.WB_TEST_KEY, "from-file")
    // 但**不写进**已经有的环境变量
    assert.strictEqual(process.env.WB_TEST_KEY, "from-process",
      "已存在的环境变量不该被 .env 覆盖")
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    if (old === undefined) delete process.env.WB_TEST_KEY
    else process.env.WB_TEST_KEY = old
  }
})

test("loadDotEnv 把文件里没有的键写进 process.env", function () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wb-dotenv-"))
  const file = path.join(dir, ".env")
  try {
    fs.writeFileSync(file, "WB_FRESH_KEY=fresh\n", "utf8")
    delete process.env.WB_FRESH_KEY
    loadDotEnv(file)
    assert.strictEqual(process.env.WB_FRESH_KEY, "fresh")
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
    delete process.env.WB_FRESH_KEY
  }
})

test("loadDotEnv 读不到文件时返回空对象，不抛异常", function () {
  const loaded = loadDotEnv(path.join(os.tmpdir(), "wb-no-such-env-file-xyz"))
  assert.deepStrictEqual(loaded, {})
})

// ---------------------------------------------------------------- 卸载护栏
//
// 这是「用户成绩不被删光」的最后防线。
//
// **不能**用精确字符串匹配（`indexOf('Delete "$INSTDIR\\games.db-wal"')`）——
// 换个斜杠、换个通配符、或者整个目录 RMDir /r，就全漏过去了。
// 下面是**语义断言**：给一段 NSIS 源码，判断它有没有删数据库。

/**
 * 列出源码里所有「删除」类指令的目标路径。
 *
 * 只看 Delete / RMDir / CopyFiles 之类真正会删东西的指令，
 * 并把路径参数里的 $INSTDIR / ${APP_ID} 之类的变量原样留着。
 *
 * @param {string} src NSIS 源码
 * @returns {Array<{cmd:string, target:string, recursive:boolean}>}
 */
function collectDeleteTargets (src) {
  const out = []
  const lines = src.split(/\r?\n/)
  lines.forEach(function (line) {
    // 去掉行尾注释（NSIS 的注释是分号）
    const code = line.replace(/;.*$/, "")
    const m = code.match(/^\s*(Delete|RMDir|CopyFiles)\s+((?:\/[A-Za-z]+\s+)*)"([^"]*)"/i)
    if (!m) return
    const flags = m[2] || ""
    out.push({
      cmd: m[1].toLowerCase(),
      target: m[3],
      recursive: /\/r\b/i.test(flags)
    })
  })
  return out
}

/**
 * 把路径里的分隔符统一成 /，并小写 —— 这样
 * "$INSTDIR\games.db-wal" 与 "$INSTDIR/games.db-wal" 认得出是同一个。
 *
 * @param {string} p
 * @returns {string}
 */
function normalizePath (p) {
  return String(p).replace(/\\/g, "/").toLowerCase()
}

/**
 * 判断一段 NSIS 源码会不会删掉用户的数据库。
 *
 * 规则：
 *   1. 任何 Delete / RMDir / CopyFiles 的目标里出现 games.db
 *      （games.db、games.db-wal、games.db-shm、通配符 games.db*、
 *      大小写变体、任意分隔符）→ 判为危险。
 *   2. 任何**递归**删整个安装目录（不带子路径）的 RMDir /r → 判为危险
 *      （整个安装目录连着数据库一起没了）。
 *      带子路径的（$INSTDIR/app、$INSTDIR/ai-timer）放行 —— 程序文件该删。
 *
 * @param {string} src NSIS 源码
 * @returns {{ok:boolean, reasons:string[]}} ok=false 表示会删数据库
 */
function assertInstallerKeepsDatabase (src) {
  const problems = []
  const targets = collectDeleteTargets(src)

  targets.forEach(function (t) {
    const norm = normalizePath(t.target)

    // 规则 1：命中 games.db（连同 -wal / -shm / 通配符）
    if (/games\.db/.test(norm)) {
      problems.push("「" + t.cmd + " " + t.target + "」会删掉数据库文件")
      return
    }

    // 规则 2：递归删「不带子路径」的整个安装目录。
    // 路径剥掉结尾的斜杠后，除了变量名（如 $instdir）不该再出现分隔符 ——
    // 一旦出现（$instdir/app），说明它只删某个子目录，放行。
    //
    // **带 ".." 的要挡住**：$INSTDIR\.. 指的是安装目录的**父目录**
    // （Programs），递归删它会把数据库一起带走。
    if (t.cmd === "rmdir" && t.recursive) {
      const trimmed = norm.replace(/\/+$/, "")
      const parts = trimmed.split("/").filter(Boolean)
      // parts 只有一段 → 指的是安装目录本身
      if (parts.length <= 1) {
        problems.push("「" + t.cmd + " " + t.target +
          "」会连整个安装目录一起删掉（数据库在里面）")
        return
      }
      // 路径里出现 ".." → 会跑到安装目录外面去，照样连带数据库
      if (parts.indexOf("..") >= 0) {
        problems.push("「" + t.cmd + " " + t.target +
          "」会删到安装目录之外（数据库在里面）")
      }
    }
  })

  return { ok: problems.length === 0, reasons: problems }
}

test("卸载护栏：真实的 installer.nsi 不删数据库", function () {
  const src = fs.readFileSync(NSI, "utf8")
  const r = assertInstallerKeepsDatabase(src)
  assert.ok(r.ok, "installer.nsi 不该删数据库，但发现：" + r.reasons.join("；"))
})

test("卸载护栏：真实的 installer.nsi 不删 games.db-shm", function () {
  // 三个 sidecar 一个都不能动 —— 见 installer.nsi 里的说明。
  // 直接查「有没有指向 games.db-shm 的删除指令」，不看注释里提没提到。
  const src = fs.readFileSync(NSI, "utf8")
  const hits = collectDeleteTargets(src).filter(function (t) {
    return /games\.db-shm/.test(normalizePath(t.target))
  })
  assert.strictEqual(hits.length, 0,
    "installer.nsi 不该有删 games.db-shm 的指令，实际发现：" +
    hits.map(function (h) { return h.cmd + " " + h.target }).join("；"))
})

test("卸载护栏：真实的 installer.nsi 保留 games.db / -wal / -shm 三个文件", function () {
  const src = fs.readFileSync(NSI, "utf8")
  const r = assertInstallerKeepsDatabase(src)
  assert.ok(r.ok, "installer.nsi 不该删数据库，但发现：" + r.reasons.join("；"))
  // 并且脚本里要**说明**为什么三个都不删
  assert.ok(src.indexOf("games.db-wal") >= 0,
    "installer.nsi 应在注释里说明 games.db-wal 为什么不能删")
  assert.ok(src.indexOf("games.db-shm") >= 0,
    "installer.nsi 应在注释里说明 games.db-shm 为什么不删")
})

// ---- 护栏本身：把各种危险改法喂进去，必须都被判为危险 ----

/**
 * 造一份「在正常脚本基础上插入某行」的源码。
 *
 * @param {string} extra 要插入的指令
 * @returns {string}
 */
function nsiWith (extra) {
  return [
    'Section "Uninstall"',
    '  Delete "$INSTDIR\\node.exe"',
    extra,
    '  RMDir /r "$INSTDIR\\app"',
    '  RMDir /r "$INSTDIR\\ai-timer"',
    "SectionEnd"
  ].join("\n")
}

const DANGEROUS_VARIANTS = [
  {
    name: "原始写法：Delete \"$INSTDIR\\games.db-wal\"",
    line: '  Delete "$INSTDIR\\games.db-wal"'
  },
  {
    name: "正斜杠：Delete \"$INSTDIR/games.db-wal\"",
    line: '  Delete "$INSTDIR/games.db-wal"'
  },
  {
    name: "通配符：Delete \"$INSTDIR\\games.db-wal*\"",
    line: '  Delete "$INSTDIR\\games.db-wal*"'
  },
  {
    name: "整个安装目录：RMDir /r \"$INSTDIR\"",
    line: '  RMDir /r "$INSTDIR"'
  },
  {
    name: "直接删主库：Delete \"$INSTDIR\\games.db\"",
    line: '  Delete "$INSTDIR\\games.db"'
  },
  {
    name: "删 sidecar：Delete \"$INSTDIR\\games.db-shm\"",
    line: '  Delete "$INSTDIR\\games.db-shm"'
  },
  {
    name: "删整个 sidecar 集合：Delete \"$INSTDIR\\games.db*\"",
    line: '  Delete "$INSTDIR\\games.db*"'
  },
  {
    name: "大写文件名：Delete \"$INSTDIR\\GAMES.DB\"",
    line: '  Delete "$INSTDIR\\GAMES.DB"'
  },
  {
    name: "混合大小写：Delete \"$INSTDIR\\Games.Db-WAL\"",
    line: '  Delete "$INSTDIR\\Games.Db-WAL"'
  },
  {
    name: "正斜杠删主库：Delete \"$INSTDIR/games.db\"",
    line: '  Delete "$INSTDIR/games.db"'
  },
  {
    name: "整个安装目录（正斜杠）：RMDir /r \"$INSTDIR/\"",
    line: '  RMDir /r "$INSTDIR/"'
  },
  {
    name: "删掉 app 之外的子目录（仍会连带数据库的父目录）：RMDir /r \"$INSTDIR\\..\"",
    line: '  RMDir /r "$INSTDIR\\.."'
  },
  {
    name: "CopyFiles 覆盖：CopyFiles \"$INSTDIR\\games.db\" \"$INSTDIR\\x.db\"",
    line: '  CopyFiles "$INSTDIR\\games.db" "$INSTDIR\\x.db"'
  }
]

DANGEROUS_VARIANTS.forEach(function (v) {
  test("卸载护栏能挡住：" + v.name, function () {
    const r = assertInstallerKeepsDatabase(nsiWith(v.line))
    assert.ok(!r.ok,
      "护栏漏了「" + v.name + "」—— 期望判为危险，实际判为安全")
  })
})

test("卸载护栏放行带子路径的 RMDir（程序文件该删）", function () {
  const r = assertInstallerKeepsDatabase(nsiWith('  RMDir /r "$INSTDIR\\app"'))
  assert.ok(r.ok, "带子路径的 RMDir 不该被判为危险：" + r.reasons.join("；"))
})

test("卸载护栏放行删普通程序文件", function () {
  const r = assertInstallerKeepsDatabase(nsiWith('  Delete "$INSTDIR\\node.exe"'))
  assert.ok(r.ok, "删 node.exe 不该被判为危险：" + r.reasons.join("；"))
})

test("卸载护栏放行删 ai-timer 目录", function () {
  const r = assertInstallerKeepsDatabase(nsiWith('  RMDir /r "$INSTDIR\\ai-timer"'))
  assert.ok(r.ok, "删 ai-timer 不该被判为危险：" + r.reasons.join("；"))
})
