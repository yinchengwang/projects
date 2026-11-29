"use strict"
/**
 * games-db.test.js —— 游戏数据库层
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")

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
