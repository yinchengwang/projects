"use strict"
/**
 * games-storage-migration.test.js —— storage.js 的迁移入口
 */

const test = require("node:test")
const assert = require("node:assert")

const storage = require("../../shared/games/storage.js")

test("storage 暴露 migrateToDatabase", function () {
  assert.strictEqual(typeof storage.migrateToDatabase, "function")
})

test("迁移后老键被清掉", async function () {
  const data = { games_snake: JSON.stringify({ bestScore: 320 }) }
  const fake = {
    getItem: function (k) { return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null },
    removeItem: function (k) { delete data[k] },
    setItem: function () {}
  }
  const calls = []
  const meta = {}
  const api = {
    saveScore: function (rec) { calls.push(rec); return Promise.resolve({ id: 1, rank: 1, isBest: true, score: rec.score }) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) },
    getMeta: function (key) {
      return Promise.resolve(Object.prototype.hasOwnProperty.call(meta, key) ? meta[key] : null)
    },
    setMeta: function (key, value) { meta[key] = value; return Promise.resolve(true) }
  }
  const r = await storage.migrateToDatabase(api, fake)
  assert.strictEqual(r.migrated, true)
  assert.strictEqual(data.games_snake, undefined)
  assert.strictEqual(calls[0].game, "snake")
})

test("没有老数据时不报错", async function () {
  const fake = { getItem: function () { return null }, removeItem: function () {}, setItem: function () {} }
  const r = await storage.migrateToDatabase({}, fake)
  assert.strictEqual(r.migrated, false)
})

// ==================== resetAll ====================

/**
 * 造一个内存版的 localStorage。
 * @returns {object}
 */
function memStorage () {
  const data = {}
  return {
    data: data,
    getItem: function (k) { return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null },
    setItem: function (k, v) { data[k] = String(v) },
    removeItem: function (k) { delete data[k] },
    key: function (i) { const keys = Object.keys(data); return i < keys.length ? keys[i] : null },
    get length () { return Object.keys(data).length }
  }
}

test("resetAll 清掉全部 games_ 前缀的键", function () {
  const mem = memStorage()
  const saved = global.localStorage
  global.localStorage = mem
  try {
    mem.setItem("games_snake", JSON.stringify({ bestScore: 320 }))
    mem.setItem("games_sudoku", JSON.stringify({ bestScore: 100 }))
    mem.setItem("other_module", "keep")
    storage.resetAll()
    assert.strictEqual(mem.getItem("games_snake"), null)
    assert.strictEqual(mem.getItem("games_sudoku"), null)
    assert.strictEqual(mem.getItem("other_module"), "keep", "别的模块的键不该被动")
  } finally {
    global.localStorage = saved
  }
})

test("resetAll 不再把老键种回来（否则 flag 丢了会把 0 分老数据重写进库）", function () {
  const mem = memStorage()
  const saved = global.localStorage
  global.localStorage = mem
  try {
    mem.setItem("games_version", JSON.stringify(1))
    mem.setItem("games_snake", JSON.stringify({ bestScore: 320 }))
    storage.resetAll()
    // 清完就该是空的 —— 老键一旦被种回来，
    // migrateToDatabase 会把它当成「待迁移的老数据」再写进库
    assert.strictEqual(mem.getItem("games_snake"), null,
      "resetAll 不该重种 games_snake 老键")
    assert.strictEqual(mem.getItem("games_version"), null,
      "版本标记也该一起清掉")
    assert.strictEqual(mem.getItem("games_game2048"), null,
      "resetAll 不该重种任何默认键")
  } finally {
    global.localStorage = saved
  }
})
