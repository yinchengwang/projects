"use strict"
/**
 * games-migrate.test.js —— 老 localStorage 数据迁移
 */

const test = require("node:test")
const assert = require("node:assert")

const { migrateFromLocalStorage, readLegacyData } = require("../shared/games/migrate.js")

/** 造一个假 storage */
function fakeStorage (data) {
  return {
    getItem: function (k) {
      return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null
    },
    removeItem: function (k) { delete data[k] }
  }
}

/** 记录 api 调用 */
function fakeApi () {
  const calls = { scores: [], progress: [], achievements: [] }
  return {
    calls: calls,
    getScores: function () { return Promise.resolve([]) },
    saveScore: function (rec) { calls.scores.push(rec); return Promise.resolve({ id: 1, rank: 1, isBest: true, score: rec.score }) },
    saveProgress: function (g, k, v) { calls.progress.push({ game: g, key: k, value: v }); return Promise.resolve(true) },
    unlockAchievement: function (id) { calls.achievements.push(id); return Promise.resolve(true) }
  }
}

test("能读出老数据", function () {
  const st = fakeStorage({
    games_snake: JSON.stringify({ bestScore: 320 }),
    games_achievements: JSON.stringify({ unlocked: [{ id: "a", unlockedAt: 111 }], progress: {} })
  })
  const d = readLegacyData(st)
  assert.strictEqual(d.snake.bestScore, 320)
  assert.strictEqual(d.achievements.length, 1)
  assert.strictEqual(d.achievements[0].id, "a")
})

test("贪吃蛇最高分迁成一条成绩", async function () {
  const st = fakeStorage({ games_snake: JSON.stringify({ bestScore: 320 }) })
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.migrated, true)
  assert.strictEqual(r.scores, 1)
  assert.strictEqual(api.calls.scores[0].game, "snake")
  assert.strictEqual(api.calls.scores[0].score, 320)
})

test("数独章节迁成进度", async function () {
  const st = fakeStorage({
    games_sudoku: JSON.stringify({
      bestScore: 100,
      chapters: [
        { id: 1, unlocked: true, stars: { "1": 3 } },
        { id: 2, unlocked: false, stars: {} }
      ]
    })
  })
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.progress, 2)
  assert.strictEqual(api.calls.progress[0].key, "chapter:1")
  assert.deepStrictEqual(api.calls.progress[0].value.stars, { "1": 3 })
})

test("成就迁进库", async function () {
  const st = fakeStorage({
    games_achievements: JSON.stringify({
      unlocked: [{ id: "snake_score_100", unlockedAt: 111 }],
      progress: {}
    })
  })
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.achievements, 1)
  assert.strictEqual(api.calls.achievements[0], "snake_score_100")
})

test("迁移后删掉老键", async function () {
  const data = { games_snake: JSON.stringify({ bestScore: 320 }) }
  const st = fakeStorage(data)
  await migrateFromLocalStorage(fakeApi(), st)
  assert.strictEqual(data.games_snake, undefined)
})

test("没有老数据时不报错", async function () {
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, fakeStorage({}))
  assert.strictEqual(r.migrated, false)
  assert.strictEqual(r.scores, 0)
})

test("非法 JSON 的老键被跳过，不影响其它键", async function () {
  const st = fakeStorage({
    games_snake: "{ 这不是 JSON",
    games_game2048: JSON.stringify({ bestScore: 88 })
  })
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.scores, 1)
  assert.strictEqual(api.calls.scores[0].game, "game2048")
})
