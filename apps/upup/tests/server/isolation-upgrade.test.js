"use strict"
/**
 * isolation-upgrade.test.js —— Task 12 复审的升级路径回归
 *
 * 1. 两用户同 itemKey 的迁移成绩重开库后互不影响（不再跨用户合并删除）。
 * 2. 老唯一索引 (game, migrated_item) 升级后迁移写入不再 500。
 * 3. study 派生表（topics/sessions/session_queue/mastery/unit_progress）按用户隔离。
 */
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")
const { DatabaseSync } = require("node:sqlite")
const { openDb: openGamesDb } = require("../../server/games-db.js")
const { openDb: openStudyDb, createStore, withUser } = require("../../server/study/db.js")

function tmpFile (name) {
  return path.join(fs.mkdtempSync(path.join(os.tmpdir(), "upup-upgrade-")), name)
}

test("两用户同 itemKey 迁移行重开库后互不影响", function () {
  const file = tmpFile("games.db")
  const detail = JSON.stringify({ migrated: true, from: "localStorage", itemKey: "score:snake" })
  const first = openGamesDb(file)
  first.insertScore({ game: "snake", score: 10, user_id: 1, detail: JSON.parse(detail) })
  first.insertScore({ game: "snake", score: 20, user_id: 2, detail: JSON.parse(detail) })
  first.close()

  const again = openGamesDb(file)
  const a = again.getScores("snake", 20, 1)
  const b = again.getScores("snake", 20, 2)
  assert.equal(a.length, 1, "用户1 的行应保留")
  assert.equal(a[0].score, 10, "用户1 的 10 分不能被用户2 的 20 分覆盖")
  assert.equal(b.length, 1, "用户2 的行不能被删掉")
  assert.equal(b[0].score, 20)
  again.close()
})

test("老唯一索引 (game, migrated_item) 升级后迁移写入成功", function () {
  const file = tmpFile("legacy-index.db")
  // 造一个「有老索引」的库：迁移成绩写进去后建旧定义索引
  const raw = new DatabaseSync(file)
  raw.exec("CREATE TABLE scores (id INTEGER PRIMARY KEY AUTOINCREMENT, game TEXT NOT NULL, score INTEGER NOT NULL, level INTEGER, duration_ms INTEGER NOT NULL DEFAULT 0, steps INTEGER, hints INTEGER, detail TEXT, played_at INTEGER NOT NULL)")
  raw.exec("ALTER TABLE scores ADD COLUMN migrated_item TEXT")
  raw.exec("CREATE UNIQUE INDEX idx_scores_migrated_item ON scores(game, migrated_item) WHERE migrated_item IS NOT NULL AND migrated_item <> ''")
  raw.close()

  // openDb 应 DROP 旧索引并按 (user_id, game, migrated_item) 重建
  const db = openGamesDb(file)
  const raw2 = new DatabaseSync(file)
  const sql = raw2.prepare("SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_scores_migrated_item'").get().sql.toUpperCase()
  assert.ok(sql.indexOf("USER_ID") >= 0, sql)
  raw2.close()
  const r = db.insertScore({ game: "snake", score: 320, user_id: 1, detail: { migrated: true, from: "localStorage", itemKey: "score:snake" } })
  assert.ok(r.id > 0, "升级后迁移成绩应写入成功，不应 500")
  const r2 = db.insertScore({ game: "snake", score: 320, user_id: 1, detail: { migrated: true, from: "localStorage", itemKey: "score:snake" } })
  assert.equal(r2.deduped, true, "同用户同标识应命中去重")
  db.close()
})

test("study 派生表按用户隔离：topics / sessions / mastery / unit_progress", function () {
  const db = openStudyDb(":memory:")
  const store = createStore(db)
  const now = new Date().toISOString()
  withUser(1, function () {
    store.upsertTopic({ id: "algorithm:数组", track: "algorithm", first_pass: 1, attempts: 2, last_at: now, lapses: 0 })
    store.insertSession({ id: "s1", started_at: now, planned_count: 3, done_count: 1, tracks: [] })
    store.replaceQueue("s1", [{ unit_id: "u1", seq: 0, state: "pending" }])
    store.upsertMastery("unit", "u1", 0.8, now)
    store.upsertUnitProgress("u1", "done", now)
  })
  withUser(2, function () {
    assert.equal(store.listTopics().length, 0, "B 不应看到 A 的知识点")
    assert.equal(store.listSessions().length, 0, "B 不应看到 A 的会话")
    assert.equal(store.listMastery().length, 0, "B 不应看到 A 的掌握度")
    assert.equal(store.listUnitProgress().length, 0, "B 不应看到 A 的单元进度")
    assert.equal(store.listQueue("s1").length, 0, "B 不应看到 A 的会话队列")
  })
  withUser(1, function () {
    assert.equal(store.listTopics().length, 1)
    assert.equal(store.listSessions().length, 1)
    assert.equal(store.listMastery().length, 1)
    assert.equal(store.listUnitProgress().length, 1)
    assert.equal(store.listQueue("s1").length, 1)
  })
  db.close()
})
