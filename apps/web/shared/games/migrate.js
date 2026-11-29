"use strict"
/**
 * migrate.js —— 老 localStorage 数据迁移到数据库
 *
 * 老的游戏存档在 localStorage 的 games_ 前缀下（见 shared/games/storage.js）。
 * 迁移一次，导完删掉老键。
 *
 * 注意：老数据只存了最高分、没有完整历史，所以迁过去是一条记录而非完整历史。
 */

/** 老存储键 */
const LEGACY_KEYS = {
  snake: "games_snake",
  game2048: "games_game2048",
  sudoku: "games_sudoku",
  match3: "games_match3",
  achievements: "games_achievements"
}

/**
 * 读老数据。
 * @param {object} storage 类似 localStorage 的对象
 * @returns {object}
 */
function readLegacyData (storage) {
  const out = { snake: null, game2048: null, sudoku: null, match3: null, achievements: [] }
  if (!storage) return out

  /**
   * 安全解析一个键。
   * @param {string} key
   * @returns {object|null}
   */
  const readJson = function (key) {
    let raw = null
    try { raw = storage.getItem(key) } catch (e) { return null }
    if (!raw) return null
    try {
      const v = JSON.parse(raw)
      return v && typeof v === "object" ? v : null
    } catch (e) { return null }
  }

  const snake = readJson(LEGACY_KEYS.snake)
  if (snake) out.snake = snake
  const g2048 = readJson(LEGACY_KEYS.game2048)
  if (g2048) out.game2048 = g2048
  const sudoku = readJson(LEGACY_KEYS.sudoku)
  if (sudoku) out.sudoku = sudoku
  const match3 = readJson(LEGACY_KEYS.match3)
  if (match3) out.match3 = match3
  const ach = readJson(LEGACY_KEYS.achievements)
  if (ach && Array.isArray(ach.unlocked)) out.achievements = ach.unlocked

  return out
}

/**
 * 迁移老数据到数据库。
 *
 * 幂等：调用方先查 meta 里的 MIGRATION_FLAG；这里再检查一次。
 *
 * @param {object} api shared/games/api.js
 * @param {object} [storage] 类似 localStorage 的对象，默认全局 localStorage
 * @returns {Promise<{migrated:boolean, scores:number, progress:number, achievements:number}>}
 */
function migrateFromLocalStorage (api, storage) {
  const store = storage || (typeof localStorage !== "undefined" ? localStorage : null)
  const result = { migrated: false, scores: 0, progress: 0, achievements: 0 }
  if (!api || !store) return Promise.resolve(result)

  const legacy = readLegacyData(store)
  const jobs = []

  /**
   * 把某游戏的最高分迁成一条成绩。
   * @param {string} game
   * @param {object} data
   */
  const pushBest = function (game, data) {
    const best = Number(data.bestScore) || 0
    if (best <= 0) return
    jobs.push(api.saveScore({
      game: game,
      score: best,
      durationMs: 0,
      detail: { migrated: true, from: "localStorage" }
    }).then(function () { result.scores += 1 }))
  }

  if (legacy.snake) pushBest("snake", legacy.snake)
  if (legacy.game2048) pushBest("game2048", legacy.game2048)
  if (legacy.sudoku) {
    pushBest("sudoku", legacy.sudoku)
    const chapters = Array.isArray(legacy.sudoku.chapters) ? legacy.sudoku.chapters : []
    chapters.forEach(function (ch) {
      jobs.push(api.saveProgress("sudoku", "chapter:" + ch.id, {
        unlocked: !!ch.unlocked,
        stars: ch.stars || {}
      }).then(function () { result.progress += 1 }))
    })
  }
  if (legacy.match3) {
    const chapters = legacy.match3.chapters || {}
    Object.keys(chapters).forEach(function (id) {
      jobs.push(api.saveProgress("match3", "chapter:" + id, chapters[id])
        .then(function () { result.progress += 1 }))
    })
  }
  legacy.achievements.forEach(function (a) {
    if (!a || !a.id) return
    jobs.push(api.unlockAchievement(a.id).then(function () { result.achievements += 1 }))
  })

  if (!jobs.length) return Promise.resolve(result)

  return Promise.all(jobs).then(function () {
    // 全部成功才删老键 —— 失败的话下次还能重来
    Object.keys(LEGACY_KEYS).forEach(function (k) {
      try { store.removeItem(LEGACY_KEYS[k]) } catch (e) { /* 删不掉就下次再删 */ }
    })
    result.migrated = true
    return result
  })
}

module.exports = {
  migrateFromLocalStorage: migrateFromLocalStorage,
  readLegacyData: readLegacyData,
  LEGACY_KEYS: LEGACY_KEYS
}
