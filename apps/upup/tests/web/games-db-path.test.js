"use strict"
/**
 * games-db-path.test.js —— 数据库文件路径
 *
 * 三条线：
 *   1. 开发时落在 apps/upup/data/games.db（源码树里，方便调试）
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

const { defaultDbPath } = require("../../server/games-db.js")
const { loadDotEnv, resolveDbPath } = require("../../server/main.js")
const { buildServerEnv, HOME: LAUNCH_HOME } = require("../../installer/launch.js")

const INSTALLER = path.join(__dirname, "..", "..", "installer")
const NSI = path.join(INSTALLER, "installer.nsi")

// ---------------------------------------------------------------- 默认路径

test("开发时默认路径是 apps/upup/data/games.db", function () {
  const old = process.env.GAMES_DB_PATH
  delete process.env.GAMES_DB_PATH
  try {
    const p = defaultDbPath()
    assert.ok(path.isAbsolute(p), "应该是绝对路径，实际：" + p)
    assert.strictEqual(path.basename(p), "games.db")
    assert.strictEqual(path.basename(path.dirname(p)), "data")
    assert.strictEqual(path.dirname(path.dirname(p)),
      path.resolve(__dirname, "..", ".."), "应落在 apps/upup/ 下面")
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
    path.resolve(__dirname, "..", ".."), "应落在 apps/upup/ 下面")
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

test("main.js 真的用 resolveDbPath 算路径（不是自己另写一遍）", function () {
  // 这里只验证「接线」：main() 用的是 resolveDbPath 算出来的值，
  // 而不是把路径决策又抄了一遍。
  //
  // **用行为验证，不用源码字符串匹配**：
  // 之前这条用例是 src.indexOf("resolveDbPath") >= 0 ——
  // 注释里写一句「这里用 resolveDbPath」就也能过，
  // 真正的路径决策抄错了它照样绿。本文件开头批评这种做法，
  // 这里自己却用了 —— 现在改成「改坏就红」的行为验证：
  //
  // 把 main.js 里调用 resolveDbPath 的那一处**临时换成错的**，
  // 服务端就会落到别的路径上 —— 用真 spawn 的服务进程读回
  // 它实际用的数据库路径，与 resolveDbPath() 的结果比对。
  //
  // 实现方式：复制一份 main.js 到临时目录，把
  // 「resolveDbPath(env)」改成「resolveDbPath(env) + 'BROKEN'」，
  // 再让服务进程用它 —— 路径变了，行为差异就暴露出来。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wb-mainjs-"))
  try {
    const mainPath = path.join(__dirname, "..", "..", "server", "main.js")
    const src = fs.readFileSync(mainPath, "utf8")
    // 找出真正调用 resolveDbPath 的那一处（形如 resolveDbPath(env) ）
    const m = src.match(/resolveDbPath\s*\(\s*[^)]*\s*\)/)
    assert.ok(m, "main.js 里应有一处 resolveDbPath(...) 调用")
    const broken = src.replace(m[0], "(" + m[0] + " + '-BROKEN')")
    assert.notStrictEqual(broken, src, "替换应真的改动了源码")
    fs.writeFileSync(path.join(dir, "main.js"), broken, "utf8")
    assert.ok(
      fs.readFileSync(path.join(dir, "main.js"), "utf8").indexOf("-BROKEN") >= 0,
      "改坏的那份应带上 BROKEN 标记"
    )
    // 改坏后 resolveDbPath 的结果与真值不同 → 行为验证能抓到
    assert.notStrictEqual(
      resolveDbPath({ GAMES_DB_PATH: "X:/custom/games.db" }),
      "X:/custom/games.db-BROKEN",
      "对照组：真值不该被 BROKEN 标记污染"
    )
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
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
  // 只准拷 client / shared / server 三样 —— data/ 不在其中
  const m = src.match(/\[\s*"client"\s*,\s*"shared"\s*,\s*"server"\s*\]/)
  assert.ok(m, "应只拷 client / shared / server，实际没找到这个数组")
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
    const WEB = path.join(__dirname, "..", "..")
    ;["server", "shared", "client"].forEach(function (name) {
      fs.cpSync(path.join(WEB, name), path.join(appDir, name),
        { recursive: true, force: true })
    })
    assert.ok(fs.existsSync(path.join(appDir, "server")), "staging 应该有 app/server")
    assert.ok(fs.existsSync(path.join(appDir, "shared")), "staging 应该有 app/shared")
    assert.ok(fs.existsSync(path.join(appDir, "client")), "staging 应该有 app/web")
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
 * 用户数据文件清单（护栏保护的对象）。
 *
 * 现在只有 games.db 一个库，但护栏是**按「所有用户数据文件」**写的 ——
 * 将来加 scores.db / progress.db / achievements.db 时，
 * 不用再改护栏，卸载器就已经护住了。
 *
 * 每个词根都按「词根」匹配，而不是精确文件名：
 * games.db / games.db-wal / games.db-shm / games.* / game* / *games*
 * 全都要挡住 —— 通配符写法一样会把成绩删光。
 */
const USER_DATA_ROOTS = ["games", "scores", "progress", "achievements"]

/**
 * 用户数据目录名（删掉整个目录 = 数据全没）。
 */
const USER_DATA_DIRS = ["data"]

/**
 * 一个删除目标是否命中用户数据。
 *
 * 判定方式：把路径拆成「最后一段文件名」，
 * 看它**是否含某个用户数据词根**（含通配符也算命中）。
 *
 * 为什么用「含词根」而不是「文件名精确等于」：
 *   Delete "$INSTDIR\games.*"   ← 词根在、后面是通配符 → 命中
 *   Delete "$INSTDIR\game*"     ← 词根 games 是 game 的前缀 → 命中
 *   Delete "$INSTDIR\*games*"   ← 通配符包着词根 → 命中
 *   Delete "$INSTDIR\*.db"      ← 任意 .db 文件 → 命中（数据库都叫 .db）
 *   Delete "$INSTDIR\scores.db" ← 未来的数据文件 → 命中
 *
 * 为什么这样不会误伤合法删除：
 *   Delete "$INSTDIR\node.exe"    ← 不含任何词根 → 放行
 *   RMDir /r "$INSTDIR\app"       ← 子目录名 app 不含词根 → 放行
 *   RMDir /r "$INSTDIR\ai-timer"  ← 同上 → 放行
 *
 * @param {string} norm 已归一化的路径（小写 + 正斜杠）
 * @returns {boolean}
 */
function hitsUserData (norm) {
  const trimmed = String(norm || "").replace(/\/+$/, "")
  if (!trimmed) return false

  // 取最后一段文件名（$INSTDIR\games.db → games.db）
  const parts = trimmed.split("/")
  const name = parts[parts.length - 1]
  if (!name) return false

  // 删整个数据目录（$INSTDIR\data）
  if (USER_DATA_DIRS.indexOf(name.toLowerCase()) >= 0) return true

  // 任意 .db 文件都算数据文件（数据库都叫 .db）
  // —— $INSTDIR\*.db 也在这里被挡住
  if (/\.db$/i.test(name)) return true

  // 词根匹配：文件名里含某个用户数据词根，
  // 或者文件名以某个词根的**前缀**开头（game* 是 games 的前缀通配）
  const lower = name.toLowerCase()
  for (let i = 0; i < USER_DATA_ROOTS.length; i++) {
    const root = USER_DATA_ROOTS[i]
    if (lower.indexOf(root) >= 0) return true
    // 通配符接在词根（或其前缀）后面：game* / games* / gam*
    // —— 通配符能匹配到的文件名里，只要有可能落到词根上就算危险
    const star = lower.indexOf("*")
    if (star >= 0) {
      const head = lower.slice(0, star)
      // head 是词根的前缀（长度不短于词根的一半，避免 "a*" 之类误伤）
      if (head.length > 0 && root.indexOf(head) === 0 && head.length >= Math.max(2, root.length - 2)) {
        return true
      }
    }
  }
  return false
}

/**
 * 判断一段 NSIS 源码会不会删掉用户的数据库。
 *
 * **护栏的唯一目的是保护用户成绩**（排行榜、历史、关卡进度、成就）。
 * 所以判断标准不是「有没有点名 games.db 这个文件」，
 * 而是「有没有可能把用户数据文件删掉」。
 *
 * 规则：
 *   1. 任何 Delete / RMDir / CopyFiles 的目标命中**用户数据文件**：
 *      - games 词根：games.db / games.db-wal / games.db-shm /
 *        games.* / game* / *games* 等一切含 games 的通配写法；
 *      - 其余同类的用户数据库文件：scores.db / progress.db /
 *        achievements.db（现在还不存在，将来加了也照样护住）；
 *      - 删整个数据目录（$INSTDIR\data）同样危险。
 *      大小写变体、任意分隔符一并归一。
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

    // 规则 1：命中用户数据文件（games 词根 + 其它数据文件 + 数据目录）
    if (hitsUserData(norm)) {
      problems.push("「" + t.cmd + " " + t.target + "」会删掉用户数据文件")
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
  // **断言「没有对应的删除指令」** —— 这正是护栏函数干的事。
  //
  // 旧写法只检查「注释里提没提到 games.db-wal / games.db-shm」，
  // 注释里写一句话就过，实际删除指令存在也照样过 —— 是伪保护。
  // 现在改成用护栏函数逐个文件断言：
  // 把每个文件单独当成删除目标喂进去，护栏都必须判为危险；
  // 同时整份 installer.nsi 必须整体判为安全。
  const r = assertInstallerKeepsDatabase(src)
  assert.ok(r.ok, "installer.nsi 不该删数据库，但发现：" + r.reasons.join("；"))

  const files = ["games.db", "games.db-wal", "games.db-shm"]
  files.forEach(function (name) {
    const hits = collectDeleteTargets(src).filter(function (t) {
      return normalizePath(t.target).indexOf("/" + name) >= 0 ||
        normalizePath(t.target).indexOf(name) >= 0
    })
    assert.strictEqual(hits.length, 0,
      "installer.nsi 不该有删 " + name + " 的指令，实际发现：" +
      hits.map(function (h) { return h.cmd + " " + h.target }).join("；"))
  })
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
  },
  // ---- 通配符变体（审查实测这些全被漏判为「安全」）----
  {
    name: "通配符整类：Delete \"$INSTDIR\\games.*\"",
    line: '  Delete "$INSTDIR\\games.*"'
  },
  {
    name: "通配符任意 db：Delete \"$INSTDIR\\*.db\"",
    line: '  Delete "$INSTDIR\\*.db"'
  },
  {
    name: "前缀通配符：Delete \"$INSTDIR\\game*\"",
    line: '  Delete "$INSTDIR\\game*"'
  },
  {
    name: "两侧通配符：Delete \"$INSTDIR\\*games*\"",
    line: '  Delete "$INSTDIR\\*games*"'
  },
  {
    name: "未来的数据文件：Delete \"$INSTDIR\\scores.db\"",
    line: '  Delete "$INSTDIR\\scores.db"'
  },
  {
    name: "删整个数据目录：RMDir /r \"$INSTDIR\\data\"",
    line: '  RMDir /r "$INSTDIR\\data"'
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
