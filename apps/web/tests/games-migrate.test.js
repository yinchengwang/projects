"use strict"
/**
 * games-migrate.test.js —— 老 localStorage 数据迁移
 *
 * 重点覆盖失败路径：单条写失败不该拖垮整批、不该重复写、不该删老数据。
 */

const test = require("node:test")
const assert = require("node:assert")

const {
  migrateFromLocalStorage,
  readLegacyData,
  MIGRATION_FLAG,
  MIGRATION_VERSION
} = require("../shared/games/migrate.js")

/** 造一个假 storage */
function fakeStorage (data) {
  return {
    data: data,
    getItem: function (k) {
      return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null
    },
    removeItem: function (k) { delete data[k] }
  }
}

/**
 * 记录 api 调用。
 *
 * opts.fail：函数，参数是本次调用的描述，返回 true 表示这次要失败
 * opts.removeFail：函数，参数是老键名，返回 true 表示删这个键要失败
 * opts.meta：初始 meta 内容
 *
 * @param {object} [opts]
 * @returns {object}
 */
function fakeApi (opts) {
  const o = opts || {}
  const calls = { scores: [], progress: [], achievements: [], meta: [] }
  const meta = Object.assign({}, o.meta || {})
  const fail = o.fail || function () { return false }

  const api = {
    calls: calls,
    meta: meta,

    getScores: function () { return Promise.resolve([]) },

    saveScore: function (rec) {
      if (fail({ type: "score", game: rec.game, score: rec.score })) {
        return Promise.reject(new Error("模拟写入成绩失败"))
      }
      calls.scores.push(rec)
      return Promise.resolve({ id: 1, rank: 1, isBest: true, score: rec.score })
    },

    saveProgress: function (g, k, v) {
      if (fail({ type: "progress", game: g, key: k })) {
        return Promise.reject(new Error("模拟写入进度失败"))
      }
      calls.progress.push({ game: g, key: k, value: v })
      return Promise.resolve(true)
    },

    unlockAchievement: function (id) {
      if (fail({ type: "achievement", id: id })) {
        return Promise.reject(new Error("模拟解锁成就失败"))
      }
      calls.achievements.push(id)
      return Promise.resolve(true)
    },

    getMeta: function (key) {
      calls.meta.push({ op: "get", key: key })
      return Promise.resolve(Object.prototype.hasOwnProperty.call(meta, key) ? meta[key] : null)
    },

    setMeta: function (key, value) {
      calls.meta.push({ op: "set", key: key, value: value })
      meta[key] = value
      return Promise.resolve(true)
    }
  }
  return api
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

/* ------------------------------------------------------------
 * 以下是失败路径与幂等用例
 * ---------------------------------------------------------- */

test("某个游戏写失败时老数据不被删，其它游戏照常迁", async function () {
  const data = {
    games_snake: JSON.stringify({ bestScore: 320 }),
    games_game2048: JSON.stringify({ bestScore: 88 })
  }
  const st = fakeStorage(data)
  // snake 写失败
  const api = fakeApi({ fail: function (c) { return c.type === "score" && c.game === "snake" } })
  const r = await migrateFromLocalStorage(api, st)

  assert.strictEqual(r.failed.length, 1, "失败要被记录下来")
  assert.strictEqual(r.scores, 1, "成功的游戏照常迁")
  assert.strictEqual(api.calls.scores.length, 1)
  assert.strictEqual(api.calls.scores[0].game, "game2048")
  // snake 的老数据必须留着（失败的老数据不能删）
  assert.ok(data.games_snake, "snake 迁移失败，老数据不该被删")
  // game2048 迁成功了，它的键可以删
  assert.strictEqual(data.games_game2048, undefined)
  assert.strictEqual(r.migrated, false, "整体没迁完就不该置完成标记")
})

test("部分失败后重试不会重复写已成功的条目", async function () {
  const data = {
    games_snake: JSON.stringify({ bestScore: 320 }),
    games_game2048: JSON.stringify({ bestScore: 88 })
  }
  const st = fakeStorage(data)

  // 第一次：snake 失败，game2048 成功
  let failSnake = true
  const api = fakeApi({ fail: function (c) { return failSnake && c.type === "score" && c.game === "snake" } })
  await migrateFromLocalStorage(api, st)
  assert.strictEqual(api.calls.scores.length, 1)

  // 第二次：网络恢复，重试
  failSnake = false
  await migrateFromLocalStorage(api, st)
  assert.strictEqual(api.calls.scores.length, 2, "已迁成功的 game2048 不该被再写一遍")
  const games = api.calls.scores.map(function (s) { return s.game })
  assert.deepStrictEqual(games.sort(), ["game2048", "snake"], "每条成绩只写一次")
  // 重试成功后老键都删掉
  assert.strictEqual(data.games_snake, undefined)
  assert.strictEqual(data.games_game2048, undefined)
})

test("连续两次迁移（flag 已置位）不产生重复写入", async function () {
  const data = { games_snake: JSON.stringify({ bestScore: 320 }) }
  const st = fakeStorage(data)
  const api = fakeApi()

  const r1 = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r1.migrated, true)
  assert.strictEqual(api.calls.scores.length, 1)

  const r2 = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r2.migrated, true)
  assert.strictEqual(api.calls.scores.length, 1, "已迁过就不该再写")
  assert.strictEqual(api.calls.scores[0].score, 320)
})

test("flag 已置位时直接返回，不读老数据也不写库", async function () {
  const st = fakeStorage({ games_snake: JSON.stringify({ bestScore: 320 }) })
  const api = fakeApi({ meta: { [MIGRATION_FLAG]: MIGRATION_VERSION } })
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.migrated, true)
  assert.strictEqual(api.calls.scores.length, 0, "已迁过就不该再写成绩")
  assert.strictEqual(api.calls.progress.length, 0)
  assert.strictEqual(api.calls.achievements.length, 0)
})

test("Infinity / -Infinity / 非数字的 bestScore 被跳过，不影响其它游戏", async function () {
  const st = fakeStorage({
    games_snake: JSON.stringify({ bestScore: "Infinity" }),
    games_game2048: JSON.stringify({ bestScore: -Infinity }),
    games_sudoku: JSON.stringify({ bestScore: "abc" }),
    games_match3: JSON.stringify({ bestScore: 42 })
  })
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(api.calls.scores.length, 1, "只有合法的最高分才迁")
  assert.strictEqual(api.calls.scores[0].game, "match3")
  assert.strictEqual(api.calls.scores[0].score, 42)
  assert.strictEqual(r.scores, 1)
  assert.strictEqual(r.failed.length, 0, "非法数值不该算失败")
})

test("bestScore 是 Infinity 时不删老键（没迁成功的东西不能丢）", async function () {
  const data = { games_snake: JSON.stringify({ bestScore: "Infinity" }) }
  const st = fakeStorage(data)
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.scores, 0)
  assert.ok(data.games_snake, "没迁走的最高分不该被删掉")
})

test("非法 JSON 的老键不被删（用户数据不能静默丢失）", async function () {
  const data = {
    games_snake: "{ 这不是 JSON",
    games_game2048: JSON.stringify({ bestScore: 88 })
  }
  const st = fakeStorage(data)
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.scores, 1)
  assert.ok(data.games_snake, "解析失败的老键必须保留")
  assert.strictEqual(data.games_game2048, undefined)
})

test("删键失败时调用方能知道", async function () {
  const st = fakeStorage({ games_snake: JSON.stringify({ bestScore: 320 }) })
  // 模拟 removeItem 抛异常
  st.removeItem = function () { throw new Error("模拟删除失败") }
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.deepStrictEqual(r.removeFailed, ["games_snake"], "删不掉的键名要报出来")
  assert.strictEqual(r.removed, false)
  assert.strictEqual(r.migrated, false, "老键没删干净就不算迁完")
})

test("写 meta 的标记失败会记进 failed，不影响已迁数据", async function () {
  const st = fakeStorage({ games_snake: JSON.stringify({ bestScore: 320 }) })
  const api = fakeApi()
  const origSetMeta = api.setMeta
  api.setMeta = function (key, value) {
    if (key === MIGRATION_FLAG) return Promise.reject(new Error("模拟写标记失败"))
    return origSetMeta(key, value)
  }
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(api.calls.scores.length, 1, "数据已经迁进库了")
  assert.strictEqual(r.migrated, false)
  assert.ok(r.failed.length >= 1)
})
