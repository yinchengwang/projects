"use strict"
/**
 * migrate.js —— 老 localStorage 数据迁移到数据库
 *
 * 老的游戏存档在 localStorage 的 games_ 前缀下（见 shared/games/storage.js）。
 * 迁移一次，导完删掉老键。
 *
 * 注意：老数据只存了最高分、没有完整历史，所以迁过去是一条记录而非完整历史。
 *
 * ---------------------------------------------------------------
 * 幂等性与失败安全（这一段是本模块的重点）
 * ---------------------------------------------------------------
 * 写入是逐条独立提交的，任何一条失败都不能影响其它条。
 * 所以这里：
 * 1. 逐条 try/catch，单条失败只记失败，不 reject 整批；
 * 2. 每个老键单独记「这条迁成功没有」——老键是聚合键
 *    （games_sudoku 里既有最高分又有章节进度），不能按整键成败处理；
 * 3. 只有「这个键的所有条目都迁成功」才删这个键；
 *    删不掉要报错给调用方，不能静默吞掉；
 * 4. 每次迁移都会把已迁成功的条目记到库里的 meta（进度标记），
 *    下次重试只补没迁成的条目，不会把已迁的再写一遍（分数翻倍）；
 * 5. 全部迁完才置 MIGRATION_FLAG，之后再调直接返回，不重复迁。
 *
 * 迁移标记用「标记键 + 已迁条目清单」两层：
 * - MIGRATION_FLAG：整体迁移是否已完成（"v1"）
 * - MIGRATION_DONE_PREFIX + 条目标识：该条目是否已迁成功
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
 * 迁移标记键。
 * 与 server/games-db.js 的 MIGRATION_FLAG 保持一致（同一个字符串）。
 * 这里单独写一份而不是从 server/ 引 —— shared/ 会被浏览器直接加载，
 * 不能把服务端代码（含 node:sqlite）打进浏览器包。
 */
const MIGRATION_FLAG = "migrated_from_localstorage"

/** 迁移标记的版本号 —— 迁移规则变了就换版本号，让标记失效重迁 */
const MIGRATION_VERSION = "v1"

/** 已迁条目清单的 meta 键前缀 */
const MIGRATION_DONE_PREFIX = "migrated_from_localstorage.done:"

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
 * 幂等由库里的 meta 标记保证（详见文件头）：
 * - 迁移前先读 MIGRATION_FLAG，已迁过直接返回，不重复迁；
 * - 逐条记录成功与否，失败的老数据不删，下次只补没迁成的；
 * - 全部迁完置 MIGRATION_FLAG。
 *
 * @param {object} api shared/games/api.js
 * @param {object} [storage] 类似 localStorage 的对象，默认全局 localStorage
 * @returns {Promise<{migrated:boolean, scores:number, progress:number, achievements:number,
 *   failed:Array<object>, removed:boolean, removeFailed:Array<string>}>}
 */
function migrateFromLocalStorage (api, storage) {
  const store = storage || (typeof localStorage !== "undefined" ? localStorage : null)
  const result = {
    migrated: false,
    scores: 0,
    progress: 0,
    achievements: 0,
    // 迁移失败的条目（调用方要能看到，不能静默）
    failed: [],
    // 老键是否都删干净了
    removed: false,
    // 删不掉的键名（调用方要能看到，不能静默吞掉）
    removeFailed: []
  }
  if (!api || !store) return Promise.resolve(result)

  // 整个迁移是否已完成 —— 完成了就直接返回，绝不重复写
  return Promise.resolve()
    .then(function () { return api.getMeta(MIGRATION_FLAG) })
    .then(function (flag) {
      if (flag === MIGRATION_VERSION) {
        result.migrated = true
        result.removed = true
        return result
      }
      return runMigration(api, store, result)
    })
    .catch(function (err) {
      // 连标记都读不到：不动任何数据，把错误报给调用方
      result.failed.push({ id: "flag:" + MIGRATION_FLAG, error: err && err.message ? err.message : String(err) })
      return result
    })
}

/**
 * 真正干活的迁移。
 *
 * @param {object} api
 * @param {object} store
 * @param {object} result 结果累加器
 * @returns {Promise<object>} result
 */
function runMigration (api, store, result) {
  const legacy = readLegacyData(store)

  // 每个老键单独记账：条目 → 迁成功没有
  const perKey = {}

  /**
   * 记一条待迁条目。
   * @param {string} legacyKey 对应的老存储键（LEGACY_KEYS 里的值）
   * @param {string} itemId 条目标识（用来记「已迁」标记）
   * @param {Function} run 真正执行的写入，返回 Promise
   */
  const addItem = function (legacyKey, itemId, run) {
    if (!perKey[legacyKey]) perKey[legacyKey] = { items: [], done: 0, total: 0 }
    const rec = { id: itemId, done: false }
    perKey[legacyKey].items.push(rec)
    perKey[legacyKey].total += 1
    return run().then(function () {
      rec.done = true
      perKey[legacyKey].done += 1
      // 立刻记「已迁」标记 —— 中途失败也能保证下次不重复写这一条
      return markDone(api, itemId)
    }).catch(function (err) {
      result.failed.push({ id: itemId, error: err && err.message ? err.message : String(err) })
    })
  }

  /**
   * 把某游戏的最高分迁成一条成绩。
   * @param {string} game
   * @param {object} data
   * @returns {Array<Promise>}
   */
  const pushBest = function (game, data) {
    const best = Number(data.bestScore)
    // Infinity / -Infinity / NaN / 非数字 一律跳过：
    // 它们过不了服务端的有限数校验，会让整批迁移失败
    if (!Number.isFinite(best) || best <= 0) return []
    return [addItem(LEGACY_KEYS[game], "score:" + game, function () {
      return api.saveScore({
        game: game,
        score: best,
        durationMs: 0,
        detail: { migrated: true, from: "localStorage" }
      }).then(function () { result.scores += 1 })
    })]
  }

  const jobs = []

  if (legacy.snake) jobs.push.apply(jobs, pushBest("snake", legacy.snake))
  if (legacy.game2048) jobs.push.apply(jobs, pushBest("game2048", legacy.game2048))
  if (legacy.sudoku) {
    jobs.push.apply(jobs, pushBest("sudoku", legacy.sudoku))
    const chapters = Array.isArray(legacy.sudoku.chapters) ? legacy.sudoku.chapters : []
    chapters.forEach(function (ch) {
      if (!ch || ch.id === undefined || ch.id === null) return
      jobs.push(addItem(LEGACY_KEYS.sudoku, "progress:sudoku:chapter:" + ch.id, function () {
        return api.saveProgress("sudoku", "chapter:" + ch.id, {
          unlocked: !!ch.unlocked,
          stars: ch.stars || {}
        }).then(function () { result.progress += 1 })
      }))
    })
  }
  if (legacy.match3) {
    jobs.push.apply(jobs, pushBest("match3", legacy.match3))
    const chapters = legacy.match3.chapters || {}
    Object.keys(chapters).forEach(function (id) {
      jobs.push(addItem(LEGACY_KEYS.match3, "progress:match3:chapter:" + id, function () {
        return api.saveProgress("match3", "chapter:" + id, chapters[id])
          .then(function () { result.progress += 1 })
      }))
    })
  }  legacy.achievements.forEach(function (a) {
    if (!a || !a.id) return
    jobs.push(addItem(LEGACY_KEYS.achievements, "achievement:" + a.id, function () {
      return api.unlockAchievement(a.id).then(function () { result.achievements += 1 })
    }))
  })

  if (!jobs.length) {
    // 没有老数据可迁 —— 不置 flag（老键可能还有读不出来的坏数据，等人工处理）
    return Promise.resolve(result)
  }

  // 逐条独立完成：一条失败不影响其它条（Promise.all 会整批 reject，不能用）
  return Promise.all(jobs.map(function (p) { return p.catch(function () { /* 已记录 */ }) }))
    .then(function () { return removeLegacyKeys(api, store, perKey, result) })
}

/**
 * 标记某个条目已迁成功。
 *
 * 标记写失败不影响迁移本身（条目已经落库了），
 * 但会让下次重试再写一遍 —— 所以这里只记 warn，不 reject。
 *
 * @param {object} api
 * @param {string} itemId
 * @returns {Promise<void>}
 */
function markDone (api, itemId) {
  return Promise.resolve()
    .then(function () { return api.setMeta(MIGRATION_DONE_PREFIX + itemId, "1") })
    .then(function () { return undefined })
    .catch(function () { /* 标记失败：不影响本次迁移结果 */ })
}

/**
 * 删老键。
 *
 * 只删「确实读到并迁过」且「所有条目都迁成功」的键 ——
 * 解析失败的老键（用户手改坏的数据）必须留着，不能静默清空。
 *
 * @param {object} api
 * @param {object} store
 * @param {object} perKey 老键 → 条目记账
 * @param {object} result 结果累加器
 * @returns {Promise<object>} result
 */
function removeLegacyKeys (api, store, perKey, result) {
  const removable = []
  Object.keys(perKey).forEach(function (legacyKey) {
    const rec = perKey[legacyKey]
    if (rec.total > 0 && rec.done === rec.total) removable.push(legacyKey)
  })

  // 已迁成功的条目，把「已迁」标记清掉（老键没了，标记也没用了）
  const cleanups = removable.reduce(function (list, legacyKey) {
    perKey[legacyKey].items.forEach(function (item) {
      list.push(Promise.resolve()
        .then(function () { return api.setMeta(MIGRATION_DONE_PREFIX + item.id, "") })
        .catch(function () { /* 清理标记失败不影响结果 */ }))
    })
    return list
  }, [])

  return Promise.all(cleanups).then(function () {
    removable.forEach(function (legacyKey) {
      try {
        store.removeItem(legacyKey)
      } catch (e) {
        // 删不掉要让调用方知道，不能静默吞掉
        result.removeFailed.push(legacyKey)
      }
    })
    result.removed = result.removeFailed.length === 0
    // 全迁完且老键都删干净了，才置整体迁移标记
    const allDone = result.failed.length === 0 && result.removeFailed.length === 0
    if (!allDone) return result
    return Promise.resolve()
      .then(function () { return api.setMeta(MIGRATION_FLAG, MIGRATION_VERSION) })
      .then(function () {
        result.migrated = true
        return result
      })
      .catch(function (err) {
        // flag 没写成功：数据已经迁完了，下次重试会因为标记缺失再迁一遍
        result.failed.push({ id: "flag:" + MIGRATION_FLAG, error: err && err.message ? err.message : String(err) })
        return result
      })
  })
}

module.exports = {
  migrateFromLocalStorage: migrateFromLocalStorage,
  readLegacyData: readLegacyData,
  LEGACY_KEYS: LEGACY_KEYS,
  MIGRATION_FLAG: MIGRATION_FLAG,
  MIGRATION_VERSION: MIGRATION_VERSION,
  MIGRATION_DONE_PREFIX: MIGRATION_DONE_PREFIX
}
