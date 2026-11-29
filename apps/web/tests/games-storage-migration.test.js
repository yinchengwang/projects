"use strict"
/**
 * games-storage-migration.test.js —— storage.js 的迁移入口
 */

const test = require("node:test")
const assert = require("node:assert")

const storage = require("../shared/games/storage.js")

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
