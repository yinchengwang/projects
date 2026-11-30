"use strict"
/**
 * games-db.test.js —— 游戏数据库层
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { DatabaseSync } = require("node:sqlite")

const { openDb, defaultDbPath, MIGRATION_FLAG } = require("../../server/games-db.js")
const { MIGRATED_FROM, MIGRATION_ITEM_KEY } = require("../../shared/games/constants.js")

/** 每个用例一个临时库 */
function tempDb () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-"))
  const db = openDb(path.join(dir, "test.db"))
  return { db: db, dir: dir }
}

test("数据库文件会被创建", function () {
  const t = tempDb()
  try {
    assert.ok(fs.existsSync(path.join(t.dir, "test.db")))
  } finally { t.db.close() }
})

test("写入一局成绩后能读回来", function () {
  const t = tempDb()
  try {
    const r = t.db.insertScore({ game: "snake", score: 120, durationMs: 30000 })
    assert.ok(r.id > 0)
    const list = t.db.getScores("snake", 20)
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].score, 120)
    assert.strictEqual(list[0].game, "snake")
  } finally { t.db.close() }
})

test("排行榜按分数倒序", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "tetris", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 300, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 200, durationMs: 1000 })
    const list = t.db.getScores("tetris", 20)
    assert.deepStrictEqual(list.map(function (x) { return x.score }), [300, 200, 100])
  } finally { t.db.close() }
})

test("不同游戏的榜互不干扰", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 10, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 99, durationMs: 1000 })
    assert.strictEqual(t.db.getScores("snake", 20).length, 1)
    assert.strictEqual(t.db.getScores("tetris", 20).length, 1)
  } finally { t.db.close() }
})

test("insertScore 返回名次与是否破纪录", function () {
  const t = tempDb()
  try {
    const a = t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    assert.strictEqual(a.rank, 1)
    assert.strictEqual(a.isBest, true)
    const b = t.db.insertScore({ game: "snake", score: 50, durationMs: 1000 })
    assert.strictEqual(b.rank, 2)
    assert.strictEqual(b.isBest, false)
    const c = t.db.insertScore({ game: "snake", score: 150, durationMs: 1000 })
    assert.strictEqual(c.rank, 1)
    assert.strictEqual(c.isBest, true)
  } finally { t.db.close() }
})

test("统计：最高分、局数、平均分、名次", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "snake", score: 300, durationMs: 1000 })
    const s = t.db.getStats("snake")
    assert.strictEqual(s.best, 300)
    assert.strictEqual(s.plays, 2)
    assert.strictEqual(s.avg, 200)
    assert.strictEqual(s.rank, 1)
  } finally { t.db.close() }
})

test("历史记录按时间倒序，支持游戏与日期过滤", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 1, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 2, durationMs: 1000 })
    const all = t.db.getHistory({ limit: 50 })
    assert.strictEqual(all.length, 2)
    assert.ok(all[0].playedAt >= all[1].playedAt, "应按时间倒序")
    assert.strictEqual(t.db.getHistory({ game: "tetris", limit: 50 }).length, 1)
  } finally { t.db.close() }
})

test("关卡进度能存能读", function () {
  const t = tempDb()
  try {
    t.db.setProgress("sudoku", "chapter:1", { unlocked: true, stars: 3 })
    const p = t.db.getProgress("sudoku")
    assert.deepStrictEqual(p["chapter:1"], { unlocked: true, stars: 3 })
  } finally { t.db.close() }
})

test("成就能解锁且不重复解锁", function () {
  const t = tempDb()
  try {
    assert.strictEqual(t.db.unlockAchievement("snake_score_100"), true)
    assert.strictEqual(t.db.unlockAchievement("snake_score_100"), false)
    const list = t.db.getAchievements()
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].id, "snake_score_100")
  } finally { t.db.close() }
})

test("meta 能存能读", function () {
  const t = tempDb()
  try {
    assert.strictEqual(t.db.getMeta(MIGRATION_FLAG), null)
    t.db.setMeta(MIGRATION_FLAG, "v1")
    assert.strictEqual(t.db.getMeta(MIGRATION_FLAG), "v1")
  } finally { t.db.close() }
})

test("overview 汇总各游戏统计", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 200, durationMs: 1000 })
    const o = t.db.getOverview()
    assert.strictEqual(o.snake.best, 100)
    assert.strictEqual(o.snake.plays, 1)
    assert.strictEqual(o.tetris.best, 200)
  } finally { t.db.close() }
})

test("defaultDbPath 认 GAMES_DB_PATH 环境变量", function () {
  const old = process.env.GAMES_DB_PATH
  process.env.GAMES_DB_PATH = "X:/custom/games.db"
  try {
    assert.strictEqual(defaultDbPath(), "X:/custom/games.db")
  } finally {
    if (old === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = old
  }
})

test("detail 存了非法 JSON 时不抛异常，回退为 null", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "snake", score: 50, durationMs: 1000, detail: { ok: true } })
    // 另开一个连接直接写非法 JSON，绕过 insertScore 的序列化
    const raw = new DatabaseSync(path.join(t.dir, "test.db"))
    raw.prepare(
      "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    ).run("snake", 999, null, 1000, null, null, "{不是JSON", Date.now())
    raw.close()
    const rows = t.db.getScores("snake", 20)
    assert.strictEqual(rows.length, 3)
    // 合法的那条照常解析
    const good = rows.filter(function (x) { return x.score === 50 })[0]
    assert.deepStrictEqual(good.detail, { ok: true })
    // 非法的那条不能把整个查询拖垮
    const bad = rows.filter(function (x) { return x.score === 999 })[0]
    assert.strictEqual(bad.detail, null)
    // 历史记录同样不能被非法 JSON 拖垮
    const hist = t.db.getHistory({ limit: 50 })
    assert.strictEqual(hist.length, 3)
    assert.strictEqual(hist.filter(function (x) { return x.score === 999 })[0].detail, null)
  } finally { t.db.close() }
})

test("getHistory 的 from/to 传 0 走显式判断，不是「未传」", function () {
  const t = tempDb()
  try {
    // 用裸连接写入固定时间戳，便于精确构造边界
    const raw = new DatabaseSync(path.join(t.dir, "test.db"))
    raw.prepare(
      "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    ).run("snake", 1, null, 1000, null, null, null, 0)
    raw.prepare(
      "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
    ).run("snake", 2, null, 1000, null, null, null, 1000)
    raw.close()

    const all = t.db.getHistory({ limit: 50 })
    assert.strictEqual(all.length, 2)
    // from: 0 与不过滤等价（played_at >= 0 包含全部）
    const fromZero = t.db.getHistory({ from: 0, limit: 50 })
    assert.strictEqual(fromZero.length, all.length)
    assert.deepStrictEqual(
      fromZero.map(function (x) { return x.id }),
      all.map(function (x) { return x.id })
    )
    // 但 to: 0 不能被当成「未传」——它必须真的把 played_at > 0 的过滤掉
    const toZero = t.db.getHistory({ to: 0, limit: 50 })
    assert.strictEqual(toZero.length, 1, "to: 0 应只留下 played_at = 0 的那一行")
    assert.strictEqual(toZero[0].playedAt, 0)
    // from/to 一起给 0，只剩 played_at = 0 那行
    const both = t.db.getHistory({ from: 0, to: 0, limit: 50 })
    assert.strictEqual(both.length, 1)
    assert.strictEqual(both[0].playedAt, 0)
  } finally { t.db.close() }
})

test("getHistory 每次查询只 prepare 一次", function () {
  const t = tempDb()
  const orig = DatabaseSync.prototype.prepare
  let count = 0
  DatabaseSync.prototype.prepare = function (sql) {
    count++
    return orig.call(this, sql)
  }
  try {
    t.db.insertScore({ game: "snake", score: 1, durationMs: 1000 })
    count = 0
    t.db.getHistory({ limit: 50 })
    assert.strictEqual(count, 1, "getHistory 应只编译一次 SQL，实际 " + count + " 次")
  } finally {
    DatabaseSync.prototype.prepare = orig
    t.db.close()
  }
})

test("getHistory 的 from/to 过滤真的生效", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 1, durationMs: 1000 })
    t.db.insertScore({ game: "snake", score: 2, durationMs: 1000 })
    t.db.insertScore({ game: "snake", score: 3, durationMs: 1000 })
    const all = t.db.getHistory({ limit: 50 })
    assert.strictEqual(all.length, 3)
    const times = all.map(function (x) { return x.playedAt }).sort(function (a, b) { return a - b })
    const lo = times[0]
    const hi = times[2]
    // 只落在中间那条
    const mid = t.db.getHistory({ from: lo, to: hi, limit: 50 })
    assert.strictEqual(mid.length, 3, "闭区间应包含首尾")
    // 只取下界之上
    const afterLo = t.db.getHistory({ from: lo + 1, limit: 50 })
    assert.ok(afterLo.length < 3, "from 应过滤掉更早的记录")
    assert.ok(afterLo.every(function (x) { return x.playedAt > lo }))
    // 只取上界之下
    const beforeHi = t.db.getHistory({ to: hi - 1, limit: 50 })
    assert.ok(beforeHi.length < 3, "to 应过滤掉更晚的记录")
    assert.ok(beforeHi.every(function (x) { return x.playedAt < hi }))
    // 区间窄到只剩一条
    const narrow = t.db.getHistory({ from: lo, to: lo, limit: 50 })
    assert.ok(narrow.length <= 1)
    assert.ok(narrow.every(function (x) { return x.playedAt === lo }))
  } finally { t.db.close() }
})

/* ------------------------------------------------------------
 * 以下是「服务端按条目标识去重」的用例
 * ---------------------------------------------------------- */

/**
 * 造一条迁移成绩的 detail。
 * @param {string} itemKey 条目标识
 * @returns {object}
 */
function migratedDetail (itemKey) {
  const detail = { migrated: true, from: MIGRATED_FROM }
  detail[MIGRATION_ITEM_KEY] = itemKey
  return detail
}

test("同一份迁移记录写两次，库里只有一条", function () {
  // Critical 2 的服务端兜底：直接往服务端写两条一样的迁移记录 → 只有一条
  const t = tempDb()
  try {
    const rec = {
      game: "snake",
      score: 320,
      durationMs: 0,
      detail: migratedDetail("score:snake")
    }
    t.db.insertScore(rec)
    t.db.insertScore(rec)
    t.db.insertScore(rec)

    const list = t.db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "同一条迁移记录只能入库一次")
    assert.strictEqual(list[0].score, 320)
    // 局数不能翻倍
    assert.strictEqual(t.db.getStats("snake").plays, 1, "plays 不能翻倍")
  } finally { t.db.close() }
})

test("不同条目标识的迁移记录各存一条", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 320, detail: migratedDetail("score:snake") })
    t.db.insertScore({ game: "sudoku", score: 100, detail: migratedDetail("score:sudoku") })
    assert.strictEqual(t.db.getScores("snake", 20).length, 1)
    assert.strictEqual(t.db.getScores("sudoku", 20).length, 1)
  } finally { t.db.close() }
})

test("正常游戏写入的成绩不去重（每一局都是独立的一局）", function () {
  const t = tempDb()
  try {
    // 没有 migrated 标记 → 走裸 INSERT
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    assert.strictEqual(t.db.getScores("snake", 20).length, 3,
      "正常写入不能被去重 —— 那是用户真实打的三局")
    assert.strictEqual(t.db.getStats("snake").plays, 3)
  } finally { t.db.close() }
})

test("迁移去重不影响带 detail 但没有迁移标记的正常成绩", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, detail: { level: 3 } })
    t.db.insertScore({ game: "snake", score: 200, detail: { level: 3 } })
    assert.strictEqual(t.db.getScores("snake", 20).length, 2)
  } finally { t.db.close() }
})

test("迁移条目标识非法时按普通成绩处理（不参与去重）", function () {
  const t = tempDb()
  try {
    // itemKey 不是字符串
    t.db.insertScore({ game: "snake", score: 1, detail: { migrated: true, from: MIGRATED_FROM, itemKey: 123 } })
    // itemKey 超长
    t.db.insertScore({
      game: "snake", score: 2,
      detail: { migrated: true, from: MIGRATED_FROM, itemKey: "x".repeat(500) }
    })
    // itemKey 含非法字符
    t.db.insertScore({
      game: "snake", score: 3,
      detail: { migrated: true, from: MIGRATED_FROM, itemKey: "a b'c" }
    })
    assert.strictEqual(t.db.getScores("snake", 20).length, 3,
      "非法标识不该被当成迁移成绩去重")
  } finally { t.db.close() }
})

test("迁移成绩重复写时分数取较大值（不让用户分数被旧值覆盖）", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, detail: migratedDetail("score:snake") })
    t.db.insertScore({ game: "snake", score: 320, detail: migratedDetail("score:snake") })
    const list = t.db.getScores("snake", 20)
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].score, 320, "重复写不能把用户分数改小")
  } finally { t.db.close() }
})

test("迁移成绩重复写时保留最早的时间戳", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, detail: migratedDetail("score:snake") })
    const first = t.db.getScores("snake", 20)[0].playedAt
    t.db.insertScore({ game: "snake", score: 100, detail: migratedDetail("score:snake") })
    const list = t.db.getScores("snake", 20)
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].playedAt, first, "时间戳不该被后来的写入顶掉")
  } finally { t.db.close() }
})

test("库里有历史重复迁移行时，开库会合并它们并加唯一约束", function () {
  // 模拟「加约束之前就已经有重复行」的旧库
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-dup-"))
  const file = path.join(dir, "test.db")
  const raw = new DatabaseSync(file)
  raw.exec(
    "CREATE TABLE scores (" +
    "id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, score INTEGER NOT NULL, " +
    "level INTEGER, duration_ms INTEGER NOT NULL DEFAULT 0, steps INTEGER, hints INTEGER, " +
    "detail TEXT, played_at INTEGER NOT NULL)"
  )
  // 三条同一条迁移记录（模拟重复入库的历史数据）
  const detail = JSON.stringify(migratedDetail("score:snake"))
  raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
  ).run("snake", 320, null, 0, null, null, detail, 1000)
  raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
  ).run("snake", 320, null, 0, null, null, detail, 2000)
  raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
  ).run("snake", 320, null, 0, null, null, detail, 3000)
  // 一条正常成绩（不能被合并掉）
  raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
  ).run("snake", 50, null, 0, null, null, null, 1000)
  raw.close()

  // 开库：应自动加列、合并重复、加唯一索引
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    const migrated = list.filter(function (x) { return x.detail && x.detail[MIGRATION_ITEM_KEY] })
    assert.strictEqual(migrated.length, 1, "重复的迁移行要合并成一条")
    assert.strictEqual(migrated[0].playedAt, 1000, "保留最早的那一条")
    assert.strictEqual(list.length, 2, "正常成绩不能被合并掉")

    // 唯一索引已生效：再写一次同一条不会插出第二行
    db.insertScore({ game: "snake", score: 320, detail: migratedDetail("score:snake") })
    assert.strictEqual(
      db.getScores("snake", 20).filter(function (x) {
        return x.detail && x.detail[MIGRATION_ITEM_KEY]
      }).length,
      1,
      "唯一索引要生效"
    )
  } finally { db.close() }
})

/* ------------------------------------------------------------
 * 以下是「schema 迁移不能丢用户最高分、开库不能抛」的用例
 * ---------------------------------------------------------- */

/**
 * 造一个「加约束之前的老库」文件。
 *
 * 只有 scores 表，没有 migrated_item 列 —— 模拟本项目加去重列之前的库。
 *
 * @param {Array<object>} rows 要插入的行（字段与 scores 表对齐）
 * @returns {string} 库文件路径
 */
function makeLegacyDb (rows) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-legacy-"))
  const file = path.join(dir, "test.db")
  const raw = new DatabaseSync(file)
  raw.exec(
    "CREATE TABLE scores (" +
    "id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, score INTEGER NOT NULL, " +
    "level INTEGER, duration_ms INTEGER NOT NULL DEFAULT 0, steps INTEGER, hints INTEGER, " +
    "detail TEXT, played_at INTEGER NOT NULL)"
  )
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
  )
  rows.forEach(function (r) {
    ins.run(
      r.game, r.score, r.level === undefined ? null : r.level,
      r.durationMs === undefined ? 0 : r.durationMs,
      r.steps === undefined ? null : r.steps,
      r.hints === undefined ? null : r.hints,
      r.detail === undefined ? null : r.detail,
      r.playedAt === undefined ? 1000 : r.playedAt
    )
  })
  raw.close()
  return file
}

test("合并历史重复行时保留最高分（不能把用户的高分删掉）", function () {
  // Critical 1：老库里同一条迁移记录有两行，分数不同 —— 合并后必须留下高的那条
  const file = makeLegacyDb([
    { game: "snake", score: 100, detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 1000 },
    { game: "snake", score: 320, detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 2000 }
  ])
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "重复的迁移行要合并成一条")
    assert.strictEqual(list[0].score, 320, "必须保留最高分 —— 用户的成绩不能被合并抹掉")
    assert.strictEqual(db.getStats("snake").best, 320, "最高分统计也要是 320")
    assert.strictEqual(db.getStats("snake").plays, 1, "局数不能翻倍")
  } finally { db.close() }
})

test("合并历史重复行时最高分与最早时间可以来自不同的行", function () {
  // 高分行是最早写入的，最早时间却来自另一行 —— 两条规则不能打架
  const file = makeLegacyDb([
    { game: "snake", score: 320, detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 5000 },
    { game: "snake", score: 100, detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 1000 }
  ])
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].score, 320, "分数取最高")
    assert.strictEqual(list[0].playedAt, 1000, "时间取最早（与 upsert 的 MIN 一致）")
  } finally { db.close() }
})

test("合并历史重复行时互补字段不会被丢掉", function () {
  // 一行有 steps、另一行有 hints —— 合并后两个字段都要保住
  const file = makeLegacyDb([
    {
      game: "snake", score: 320, steps: 42, hints: null,
      detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 1000
    },
    {
      game: "snake", score: 100, steps: null, hints: 7,
      detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 2000
    }
  ])
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].score, 320)
    assert.strictEqual(list[0].steps, 42, "steps 不能被丢掉")
    assert.strictEqual(list[0].hints, 7, "hints 不能被丢掉")
  } finally { db.close() }
})

test("合并历史重复行时保留行的 id 是组内最小 id", function () {
  const file = makeLegacyDb([
    { game: "snake", score: 320, detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 1000 },
    { game: "snake", score: 100, detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 2000 }
  ])
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].id, 1, "保留行的 id 应是组内最小 id（老 id 继续有效）")
  } finally { db.close() }
})

test("唯一索引已存在且库里有未回填行时，二次开库不抛异常", function () {
  // Critical 2：库开过一次（索引已建），之后又冒出未回填的重复行
  // → 二次 openDb 不能抛 UNIQUE constraint failed
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-reopen-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  // 模拟「外部工具 / 旧版代码 / 手工修库」插进来的未回填行
  const raw = new DatabaseSync(file)
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  const detail = JSON.stringify(migratedDetail("score:snake"))
  ins.run("snake", 100, null, 0, null, null, detail, 1000, null)
  ins.run("snake", 320, null, 0, null, null, detail, 2000, null)
  raw.close()

  // 这一步不能抛 —— 抛了整个游戏模块就起不来
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "重复行仍要被合并掉")
    assert.strictEqual(list[0].score, 320, "并且保留最高分")
  } finally { db.close() }
})

test("唯一索引建不出来时只记警告，openDb 仍能成功（退化成没有去重）", function () {
  // 造一个「唯一索引建不出来」的库：
  // 两行同 (game, migrated_item)，但 detail 为空 —— 合并步骤看不到它们，
  // 于是 CREATE UNIQUE INDEX 必然失败。
  // 期望：只记警告、开库照常成功 —— 退化成「没有去重」，
  // 远好过整个游戏模块起不来。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-degrade-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  raw.exec("DROP INDEX IF EXISTS idx_scores_migrated_item")
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, null, 1000, "score:snake")
  ins.run("snake", 320, null, 0, null, null, null, 2000, "score:snake")
  raw.close()

  const warns = []
  const origWarn = console.warn
  console.warn = function (msg) { warns.push(String(msg)) }
  let db = null
  try {
    db = openDb(file)
  } finally {
    console.warn = origWarn
  }
  try {
    assert.ok(db, "openDb 不能抛异常 —— 整个游戏模块会起不来")
    assert.ok(warns.length > 0, "应该有警告 —— 让问题看得见")
    assert.ok(warns.join(" ").indexOf("schema 迁移步骤失败") !== -1,
      "警告里要说明是哪一步失败了")
    // 退化成「没有去重」，但服务照常可用
    assert.strictEqual(db.getScores("snake", 20).length, 2)
  } finally { db.close() }
})

test("唯一索引建不出来时，迁移成绩仍能写进去（不能抛异常）", function () {
  // 复审 Important：唯一索引建不出来时，insertScore 的 upsert 分支
  // 会因为 "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint"
  // 直接抛异常 → 迁移成绩写不进去 → 用户的老数据永远迁不走。
  //
  // 期望：索引缺失时退化成裸 INSERT —— 写进去，不抛。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-degrade-write-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  raw.exec("DROP INDEX IF EXISTS idx_scores_migrated_item")
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, null, 1000, "score:snake")
  ins.run("snake", 320, null, 0, null, null, null, 2000, "score:snake")
  raw.close()

  const warns = []
  const origWarn = console.warn
  console.warn = function (msg) { warns.push(String(msg)) }
  let db = null
  try {
    db = openDb(file)
  } finally {
    console.warn = origWarn
  }
  try {
    assert.ok(db, "openDb 不能抛异常")

    // 关键断言：写迁移成绩不能抛
    let r = null
    assert.doesNotThrow(function () {
      r = db.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    }, "索引缺失时写迁移成绩不能抛 —— 抛了用户的老数据就永远迁不走")
    assert.ok(r && r.id > 0, "迁移成绩要真的写进去（有 id）")

    // 正常成绩也照样能写
    let r2 = null
    assert.doesNotThrow(function () {
      r2 = db.insertScore({ game: "snake", score: 50 })
    }, "正常成绩的写入路径完全不受索引缺失的影响")
    assert.ok(r2 && r2.id > 0, "正常成绩也要写进去")

    // 库里确实多出了这条迁移成绩
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 4, "两条历史重复行 + 新写的迁移成绩 + 新写的正常成绩")
    assert.ok(
      list.some(function (x) { return x.score === 500 }),
      "新写的迁移成绩要能在库里查到"
    )
    assert.ok(
      list.some(function (x) { return x.score === 50 }),
      "新写的正常成绩要能在库里查到"
    )
  } finally { db.close() }
})

test("唯一索引缺失时重复写同一条迁移成绩会留下重复行（降级的已知代价）", function () {
  // 降级成裸 INSERT 的代价：没有唯一约束兜着，同一条老数据会写进两行。
  // 这是「可迁走」换来的取舍 —— 比「完全迁不了」强。
  // 正常有索引时不会这样（那条另有用例覆盖）。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-degrade-dup-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  raw.exec("DROP INDEX IF EXISTS idx_scores_migrated_item")
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, null, 1000, "score:snake")
  ins.run("snake", 320, null, 0, null, null, null, 2000, "score:snake")
  raw.close()

  const origWarn = console.warn
  console.warn = function () {}
  let db = null
  try {
    db = openDb(file)
  } finally {
    console.warn = origWarn
  }
  try {
    db.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    db.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    const list = db.getScores("snake", 20)
    // 两条历史重复行（detail 为空）+ 两条新写的迁移成绩 = 4 行
    assert.strictEqual(list.length, 4,
      "没有唯一索引时同一条会重复入库 —— 这是已知取舍，断言把行为钉死")
    const migrated = list.filter(function (x) {
      return x.detail && x.detail[MIGRATION_ITEM_KEY]
    })
    assert.strictEqual(migrated.length, 2,
      "两次写同一条迁移成绩 → 两行都在库里（没有唯一约束去重）")
    assert.ok(db.getStats("snake").plays >= 4, "plays 会因重复行虚高 —— 降级的已知代价")
  } finally { db.close() }
})

test("唯一索引建不起来时，正常成绩的去重行为不受影响", function () {
  // 索引缺失只影响「迁移成绩」这条分支；正常成绩照旧裸 INSERT，每局独立
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-degrade-normal-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  raw.exec("DROP INDEX IF EXISTS idx_scores_migrated_item")
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, null, 1000, "score:snake")
  ins.run("snake", 320, null, 0, null, null, null, 2000, "score:snake")
  raw.close()

  const origWarn = console.warn
  console.warn = function () {}
  let db = null
  try {
    db = openDb(file)
  } finally {
    console.warn = origWarn
  }
  try {
    db.insertScore({ game: "snake", score: 10 })
    db.insertScore({ game: "snake", score: 10 })
    db.insertScore({ game: "snake", score: 10 })
    const normal = db.getScores("snake", 20).filter(function (x) { return !x.detail })
    assert.strictEqual(normal.length, 5, "两行历史重复行 + 三局正常成绩，正常成绩各自独立")
  } finally { db.close() }
})

test("老库里有无 itemKey 的重复迁移行时，开库后按 score:<游戏名> 反推合并", function () {
  // Important 1：上一轮实现之前写进去的老迁移行，detail 里没有 itemKey
  const file = makeLegacyDb([
    { game: "snake", score: 100, detail: JSON.stringify({ migrated: true, from: MIGRATED_FROM }), playedAt: 1000 },
    { game: "snake", score: 320, detail: JSON.stringify({ migrated: true, from: MIGRATED_FROM }), playedAt: 2000 }
  ])
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "老迁移行也要合并掉")
    assert.strictEqual(list[0].score, 320, "并且保留最高分")
    assert.strictEqual(db.getStats("snake").plays, 1, "局数不能翻倍")
  } finally { db.close() }
})

test("老迁移行反推出的标识与新代码写的一致 —— 新迁移能命中去重", function () {
  // 反推出来的 itemKey 必须是 score:<游戏名>，与 migrate.js 写的完全一致
  const file = makeLegacyDb([
    { game: "snake", score: 320, detail: JSON.stringify({ migrated: true, from: MIGRATED_FROM }), playedAt: 1000 }
  ])
  const db = openDb(file)
  try {
    // 新版客户端再迁一次同一条 → 应该命中同一条行，不插出第二行
    db.insertScore({ game: "snake", score: 320, detail: migratedDetail("score:snake") })
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "新迁移必须命中老行（标识要对得上）")
    assert.strictEqual(list[0].score, 320)
  } finally { db.close() }
})

test("老迁移行不会被误当成最高分之外的其它条目合并", function () {
  // 不同游戏的行各自是一条，互不影响
  const file = makeLegacyDb([
    { game: "snake", score: 320, detail: JSON.stringify({ migrated: true, from: MIGRATED_FROM }), playedAt: 1000 },
    { game: "sudoku", score: 100, detail: JSON.stringify({ migrated: true, from: MIGRATED_FROM }), playedAt: 1000 }
  ])
  const db = openDb(file)
  try {
    assert.strictEqual(db.getScores("snake", 20).length, 1)
    assert.strictEqual(db.getScores("sudoku", 20).length, 1)
    assert.strictEqual(db.getScores("snake", 20)[0].score, 320)
    assert.strictEqual(db.getScores("sudoku", 20)[0].score, 100)
  } finally { db.close() }
})

test("带迁移标记但没有 itemKey 的行，合并后仍参与去重", function () {
  // 反推的标识写进列里 → 后续的 upsert 才撞得到唯一索引
  const file = makeLegacyDb([
    { game: "snake", score: 320, detail: JSON.stringify({ migrated: true, from: MIGRATED_FROM }), playedAt: 1000 }
  ])
  const db = openDb(file)
  try {
    db.insertScore({ game: "snake", score: 320, detail: migratedDetail("score:snake") })
    db.insertScore({ game: "snake", score: 320, detail: migratedDetail("score:snake") })
    assert.strictEqual(db.getScores("snake", 20).length, 1,
      "反推的标识必须写进列里，否则新代码不会去重它")
  } finally { db.close() }
})

test("正常成绩（没有迁移标记）不会被老行反推逻辑卷进来", function () {
  const file = makeLegacyDb([
    { game: "snake", score: 100, detail: null, playedAt: 1000 },
    { game: "snake", score: 200, detail: null, playedAt: 2000 }
  ])
  const db = openDb(file)
  try {
    assert.strictEqual(db.getScores("snake", 20).length, 2, "正常成绩不能被合并")
  } finally { db.close() }
})

test("非法 JSON 的 detail 行不会拖垮开库", function () {
  const file = makeLegacyDb([
    { game: "snake", score: 100, detail: "{这不是JSON", playedAt: 1000 },
    { game: "snake", score: 320, detail: JSON.stringify(migratedDetail("score:snake")), playedAt: 2000 }
  ])
  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 2, "坏 detail 的行不能被吞掉，也不能拖垮开库")
    assert.strictEqual(db.getScores("snake", 20)[1].detail, null)
  } finally { db.close() }
})

test("正常成绩行被误填 migrated_item 列时，不会被卷进迁移合并组", function () {
  // 复审 Minor 2：deriveMigratedItem 原来「只要 migrated_item 列有值就采用」，
  // 不再检查 detail 里有没有迁移标记。
  //
  // 一个正常成绩行若被外部工具误填了 migrated_item='score:snake'，
  // 就会和真正的迁移行落进同一个合并组 →
  // 两行被归并成一行（分数取最高），**真正的迁移行被删掉**，
  // 而这行正常成绩的 detail（用户的真实游戏数据）也会被覆盖掉。
  //
  // 两条行用同一个标识，所以建库时得先 DROP 掉唯一索引。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-mislabel-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  raw.exec("DROP INDEX IF EXISTS idx_scores_migrated_item")
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  // 一行正常成绩（detail 里是真实游戏数据，没有迁移标记），但列被误填了
  ins.run("snake", 999, null, 0, null, null, JSON.stringify({ level: 3 }), 1000, "score:snake")
  // 一行真正的迁移成绩，标识同样是 score:snake → 两者会落进同一个合并组
  const detail = JSON.stringify(migratedDetail("score:snake"))
  ins.run("snake", 320, null, 0, null, null, detail, 2000, "score:snake")
  raw.close()

  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    // 正常成绩（999 分）必须还在 —— 它是用户真实打的一局
    const normal = list.filter(function (x) { return x.score === 999 })
    assert.strictEqual(normal.length, 1, "正常成绩行不能被吃掉")
    assert.deepStrictEqual(normal[0].detail, { level: 3 },
      "正常成绩的 detail 是用户的真实游戏数据，不能被迁移行的 detail 覆盖")
    // 真正的迁移成绩也不能被合并掉
    const migrated = list.filter(function (x) { return x.score === 320 })
    assert.strictEqual(migrated.length, 1, "真正的迁移成绩不能被正常成绩挤掉")
    assert.ok(migrated[0].detail && migrated[0].detail[MIGRATION_ITEM_KEY],
      "迁移行的迁移标记不能被覆盖掉")
  } finally { db.close() }
})

test("migrated_item 列被误填的正常成绩行，不会被回填逻辑改成迁移行", function () {
  // 同上，但从回填那条路径验证：backfillMigratedItem 只处理「列是空」的行，
  // 误填的行本来就有列值，不该被回填动；
  // 关键是 deriveMigratedItem 不再因为「列有值」就把它认成迁移行。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-mislabel2-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  // 正常成绩，列被误填
  ins.run("snake", 100, null, 0, null, null, null, 1000, "score:snake")
  raw.close()

  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "正常成绩不能被吃掉")
    assert.strictEqual(list[0].score, 100)
    assert.strictEqual(list[0].detail, null, "正常成绩的 detail 不该被改写成迁移标记")
  } finally { db.close() }
})

test("保留行的 id 是组内最小 id，与查询返回顺序无关", function () {
  // 复审 Minor 1：keepId 原来取的是「查询结果第一行」的 id，
  // 而那个 SELECT 没有 ORDER BY —— 依赖 SQLite 未声明的扫描顺序。
  // 现在 keepId 用 Math.min 算（与顺序无关），查询也显式 ORDER BY id。
  //
  // 断言的是**契约**（保留行的 id = 组内最小 id），
  // 而不是「第一行是谁」—— 契约与查询顺序无关，才不会随 SQLite 变化而失效。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-keepid-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  const detail = JSON.stringify(migratedDetail("score:snake"))
  // 先插一条别的行，把 id 序列拉开
  ins.run("other", 999, null, 0, null, null, null, 500, null)
  ins.run("snake", 100, null, 0, null, null, detail, 1000, null)
  ins.run("snake", 320, null, 0, null, null, detail, 2000, null)
  ins.run("snake", 250, null, 0, null, null, detail, 3000, null)
  raw.close()

  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "三行重复迁移行要合并成一条")
    assert.strictEqual(list[0].score, 320, "保留最高分")
    // 三条 snake 行的 id 分别是 2、3、4，最小 id 是 2
    assert.strictEqual(list[0].id, 2, "保留行的 id 必须是组内最小 id（老 id 继续有效）")
  } finally { db.close() }
})

/* ------------------------------------------------------------
 * 以下是「索引运行期消失」「合并逐组容错」「降级返回值」的用例
 * ---------------------------------------------------------- */

/**
 * 造一个「唯一索引建不出来」的库文件（开库前就准备好）。
 *
 * 做法：先开一次库（索引建好），关掉，删掉索引，再插两行
 * 同 (game, migrated_item) 但 detail 为空的行 ——
 * 合并步骤看不到它们，于是 CREATE UNIQUE INDEX 必然失败，
 * openDb 会走「降级路径」（裸 INSERT）。
 *
 * @param {string} prefix 临时目录前缀
 * @returns {string} 库文件路径
 */
function makeDegradedDbFile (prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  raw.exec("DROP INDEX IF EXISTS idx_scores_migrated_item")
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  ins.run("snake", 100, null, 0, null, null, null, 1000, "score:snake")
  ins.run("snake", 320, null, 0, null, null, null, 2000, "score:snake")
  raw.close()
  return file
}

/**
 * 造一条「detail 不同但条目标识相同」的迁移行 detail。
 *
 * 用途：让同一组里的几行 detail 字符串**排序不同** ——
 * 这样按 detail 建的部分索引就能把查询返回顺序打乱
 * （SQLite 命中部分索引时会走 "SEARCH scores USING INDEX"，
 *  返回顺序按索引列排，不是按 rowid）。
 *
 * @param {string} itemKey 条目标识
 * @param {string} sortKey 排序用的前缀（决定 detail 字符串的字典序）
 * @returns {string} detail 的 JSON 字符串
 */
function detailWithSortPrefix (itemKey, sortKey) {
  // key 的插入顺序决定 JSON.stringify 出来的字符串顺序
  const obj = {}
  obj[sortKey] = 1
  obj.migrated = true
  obj.from = MIGRATED_FROM
  obj[MIGRATION_ITEM_KEY] = itemKey
  return JSON.stringify(obj)
}

test("唯一索引在运行期被删掉后，写迁移成绩降级不抛（老数据不能永远迁不走）", function () {
  // Important 1：hasUniqueIndex 只是 openDb 那一刻的**一次性快照**。
  // 索引在开库之后被外部删掉（外部工具 / 旧版代码 / 手工修库 / 别的进程），
  // upsert 分支就会抛
  // "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint"
  // → 接口 500 → 迁移每轮都失败 → **用户的老数据永远迁不走**。
  //
  // 期望：upsert 抛了之后**重新探测一次索引**，
  // 确认索引真的不在了 → 转裸 INSERT → 写进去，不抛。
  const t = tempDb()
  try {
    // 先写一条正常成绩，确认开库后写入是正常的
    const ok = t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    assert.ok(ok.id > 0, "开库后写入本来是正常的")

    // 外部把唯一索引删掉
    const raw = new DatabaseSync(path.join(t.dir, "test.db"))
    raw.exec("DROP INDEX idx_scores_migrated_item")
    raw.close()

    // 关键断言：写迁移成绩不能抛
    let r = null
    assert.doesNotThrow(function () {
      r = t.db.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    }, "索引运行期消失时写迁移成绩不能抛 —— 抛了老数据就永远迁不走")

    assert.ok(r && r.id > 0, "迁移成绩要真的写进去")
    const list = t.db.getScores("snake", 20)
    assert.ok(
      list.some(function (x) { return x.score === 500 }),
      "迁移成绩要能在库里查到"
    )
  } finally { t.db.close() }
})

test("索引运行期消失后，别的数据库错误照常抛（不能把真错误伪装成成功）", function () {
  // Important 1 的另一半：降级不能变成「吞异常」。
  // 索引不在时转裸 INSERT，裸 INSERT 再失败（这里用「表都没了」模拟）
  // 就必须**照常抛**给调用方。
  const t = tempDb()
  try {
    const raw = new DatabaseSync(path.join(t.dir, "test.db"))
    raw.exec("DROP INDEX idx_scores_migrated_item")
    raw.exec("DROP TABLE scores")
    raw.close()

    assert.throws(function () {
      t.db.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    }, "库出真问题时必须抛出，不能伪装成写成功了")
  } finally { t.db.close() }
})

test("一个库的索引状态不会串到另一个库上", function () {
  // Important 1：降级状态必须是**每个库各自一份**的，
  // 不能是模块级变量 —— 否则 A 库降级会把 B 库也拖进降级路径。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-multidb-"))
  const fileA = path.join(dir, "a.db")
  const fileB = path.join(dir, "b.db")
  const dbA = openDb(fileA)
  const dbB = openDb(fileB)
  try {
    // 只把 A 库的索引删掉
    const raw = new DatabaseSync(fileA)
    raw.exec("DROP INDEX idx_scores_migrated_item")
    raw.close()

    // A 库降级：写两次同一条 → 两行（降级的已知代价）
    dbA.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    dbA.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    assert.strictEqual(dbA.getScores("snake", 20).length, 2,
      "A 库索引没了 → 降级成裸 INSERT → 会有重复行")

    // B 库索引还在：仍然幂等去重 → 只有一行
    dbB.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    dbB.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    assert.strictEqual(dbB.getScores("snake", 20).length, 1,
      "B 库的索引没被删 → 不该被 A 库的降级状态拖累")
  } finally {
    dbA.close()
    dbB.close()
  }
})

test("合并时有一组撞唯一约束，后面的组照样会被合并", function () {
  // Important 2：多行分支的 update.run 原来没包 try/catch ——
  // 异常冒到 applyMigrationDedupSchema 被 catch 掉 → 合并**半途中止**，
  // 后面还没处理的组一行都没处理。
  //
  // 构造：
  // - snake 组：两行同标识，但 (snake, score:snake) 已被「detail 为空」的
  //   那一行占着唯一索引 → 该组的 UPDATE 必然撞唯一约束 → 抛。
  // - sudoku 组：排在后面，正常可合并。
  //
  // 期望：snake 组被跳过（重复行留着，可接受），
  // 但 **sudoku 组照样合并成一行** —— 循环不能被一个组打断。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-grp-cont-"))
  const file = path.join(dir, "test.db")
  const first = openDb(file)
  first.close()

  const raw = new DatabaseSync(file)
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  )
  // 占位行：migrated_item 已占用 (snake, score:snake)，但 detail 为空
  // → 合并步骤看不见它 → snake 组的 UPDATE 会撞唯一约束
  ins.run("snake", 999, null, 0, null, null, null, 500, "score:snake")
  // snake 组的两行重复迁移行（detail 带迁移标记）
  const snakeDetail = JSON.stringify(migratedDetail("score:snake"))
  ins.run("snake", 100, null, 0, null, null, snakeDetail, 1000, null)
  ins.run("snake", 320, null, 0, null, null, snakeDetail, 2000, null)
  // sudoku 组的两行重复迁移行（排在后面）
  const sudokuDetail = JSON.stringify(migratedDetail("score:sudoku"))
  ins.run("sudoku", 50, null, 0, null, null, sudokuDetail, 3000, null)
  ins.run("sudoku", 80, null, 0, null, null, sudokuDetail, 4000, null)
  raw.close()

  const warns = []
  const origWarn = console.warn
  console.warn = function (msg) { warns.push(String(msg)) }
  let db = null
  try {
    db = openDb(file)
  } finally {
    console.warn = origWarn
  }
  try {
    assert.ok(db, "openDb 不能抛异常")

    // 关键断言：排在后面的 sudoku 组照样被合并
    const sudoku = db.getScores("sudoku", 20)
    assert.strictEqual(sudoku.length, 1,
      "snake 组撞约束不能让合并半途中止 —— 后面的组也要处理")
    assert.strictEqual(sudoku[0].score, 80, "并且保留最高分")
  } finally { db.close() }
})

test("降级写入返回的是刚插进去那行的 id，deduped 为 false", function () {
  // Minor 1：降级路径是裸 INSERT，**总是插新行**，
  // 但 id 原来取自写入前的 existing 查询、deduped 也照抄 existing ——
  // 于是「deduped=true 却造了重复行」，语义反了，id 还指向了另一行。
  const file = makeDegradedDbFile("gamedb-degrade-id-")
  const warns = []
  const origWarn = console.warn
  console.warn = function (msg) { warns.push(String(msg)) }
  let db = null
  try {
    db = openDb(file)
  } finally {
    console.warn = origWarn
  }
  try {
    const r = db.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    assert.strictEqual(r.deduped, false,
      "降级路径是裸 INSERT（插了新行），不能报 deduped=true")
    assert.ok(r.id > 0, "要有 id")

    // id 必须指向**刚插进去的那一行**
    const list = db.getScores("snake", 20)
    const inserted = list.filter(function (x) { return x.score === 500 })
    assert.strictEqual(inserted.length, 1, "刚写的那行要在库里")
    assert.strictEqual(r.id, inserted[0].id,
      "返回的 id 必须指向刚插进去的那一行，不能指向别的行")

    // 再写一次：又插一行，id 要变，deduped 还是 false
    const r2 = db.insertScore({ game: "snake", score: 500, detail: migratedDetail("score:snake") })
    assert.strictEqual(r2.deduped, false, "降级路径永远是新行，不是命中已有行")
    assert.notStrictEqual(r2.id, r.id, "两次降级写入是两条不同的行，id 不能相同")
  } finally { db.close() }
})

test("部分索引打乱扫描顺序时，保留行的 id 仍是组内最小 id", function () {
  // Minor 2：上一轮说「黑盒测不出来」是错的 ——
  // 在真实 schema 上建一个**匹配 WHERE 子句**的部分索引，
  // SQLite 就会改走 "SEARCH scores USING INDEX"，
  // 返回顺序按索引列（detail）排，不是按 rowid → 顺序真的能被打乱。
  //
  // 这里让三行的 detail 字符串按字典序排成 zzz < mmm < aaa，
  // 于是查询返回的 id 顺序是 [3, 2, 1]（按 detail 排），
  // 「查询结果第一行」是 id=3，而**组内最小 id 是 1**。
  // 保留行取错就会留下 id=3，断言能抓到。
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-partidx-"))
  const file = path.join(dir, "test.db")

  // 先造老库（只有 scores 表，没有 migrated_item 列）
  const raw = new DatabaseSync(file)
  raw.exec(
    "CREATE TABLE scores (" +
    "id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, score INTEGER NOT NULL, " +
    "level INTEGER, duration_ms INTEGER NOT NULL DEFAULT 0, steps INTEGER, hints INTEGER, " +
    "detail TEXT, played_at INTEGER NOT NULL)"
  )
  const ins = raw.prepare(
    "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
  )
  // id=1 的 detail 排在最后（zzz），id=2 排最前（aaa），id=3 居中（mmm）
  ins.run("snake", 100, null, 0, null, null, detailWithSortPrefix("score:snake", "zzz"), 1000)
  ins.run("snake", 320, null, 0, null, null, detailWithSortPrefix("score:snake", "aaa"), 2000)
  ins.run("snake", 250, null, 0, null, null, detailWithSortPrefix("score:snake", "mmm"), 3000)

  // **在开库前**建这个部分索引 —— 它匹配合并查询的 WHERE 子句，
  // SQLite 会用它代替全表扫描，返回顺序因此按 detail 排。
  raw.exec(
    "CREATE INDEX idx_detail_part ON scores(detail) WHERE detail IS NOT NULL AND detail <> ''"
  )
  raw.close()

  // 开库前先确认这个索引确实能打乱顺序（否则用例就是空转）
  const probe = new DatabaseSync(file)
  const order = probe.prepare(
    "SELECT id FROM scores WHERE detail IS NOT NULL AND detail <> ''"
  ).all().map(function (r) { return Number(r.id) })
  probe.close()
  assert.notDeepStrictEqual(order, [1, 2, 3],
    "部分索引应该把查询返回顺序打乱，实际顺序：" + JSON.stringify(order))

  const db = openDb(file)
  try {
    const list = db.getScores("snake", 20)
    assert.strictEqual(list.length, 1, "三行重复迁移行要合并成一条")
    assert.strictEqual(list[0].score, 320, "保留最高分")
    assert.strictEqual(list[0].id, 1,
      "保留行的 id 必须是**组内最小 id**，与查询返回顺序无关")
  } finally { db.close() }
})
