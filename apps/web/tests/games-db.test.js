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

const { openDb, defaultDbPath, MIGRATION_FLAG } = require("../server/games-db.js")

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
