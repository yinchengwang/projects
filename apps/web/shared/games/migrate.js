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
 * 3. 只有「这个键没有未迁走的条目」才删这个键；
 *    删不掉要报错给调用方，不能静默吞掉；
 * 4. 写某个条目之前，先读该条目的「已迁标记」
 *    （meta 里的 MIGRATION_DONE_PREFIX + 条目标识）：
 *    标记命中说明这一条上一轮已经落库了，直接跳过写入，
 *    并把它计入该老键的「已迁」计数；
 * 5. 全部迁完才置 MIGRATION_FLAG，之后再调直接返回，不重复迁。
 *
 * ---------------------------------------------------------------
 * 条目标识（itemKey）：客户端与服务端共用的去重键
 * ---------------------------------------------------------------
 * 每一条要迁的数据都有一个「条目标识」，形如：
 * - score:snake            —— 贪吃蛇最高分
 * - progress:sudoku:c2     —— 数独第 2 个章节（c2 = 章节在源数据里的序号）
 * - achievement:snake_first_blood —— 成就
 *
 * 这个标识有两个用途，**同一个字符串**：
 * 1. 客户端的「已迁标记」键：MIGRATION_DONE_PREFIX + itemKey
 * 2. 写入成绩时 detail 里的 itemKey 字段 → 服务端按 (game, itemKey) 幂等 upsert
 *
 * 为什么要服务端也去重（而不是只靠客户端标记）：
 * 客户端标记存在「标记写失败 / 进程被杀 / 两个标签页同时迁移」这些窗口，
 * 一旦窗口踩中，同一条老数据会被写进库两次 —— scores 表是裸 INSERT，
 * 重复行会让排行榜出现重复成绩、局数翻倍。
 * 服务端按 (game, itemKey) 幂等，是**最后一道兜底**：客户端怎么写都安全，
 * 跨标签页并发也一起解决。
 *
 * 条目标识为什么能稳定去重（针对「用户手改 localStorage 里的 id」）：
 * 章节进度用**章节在源数据里的序号**（c1/c2/...）而不是章节自身的 id。
 * 序号是用户改不动的结构特征 —— 改章节的 id 不会改变它在数组里的位置，
 * 所以去重照样生效。
 * 代价：用户手动删掉中间某个章节会让后面的序号移位（极端中的极端，
 * 现实里不会发生）。这个取舍在报告里写明。
 *
 * ---------------------------------------------------------------
 * 三层幂等各管一段
 * ---------------------------------------------------------------
 * - 第一层 MIGRATION_FLAG：整个迁移做完了就直接返回，什么都不做；
 * - 第二层「已迁条目标记」：单个条目上一轮是否已落库。
 *   读法是「写之前先读」—— 迁移前把所有候选条目的标记一次性并发读回来
 *   （每个条目一次 HTTP 往返太慢），命中就跳过写入；
 * - 第三层「服务端去重」：按 (game, itemKey) 幂等 upsert，
 *   兜住第二层的所有失效窗口；
 * - 第四层「老键删除条件」：只有该键下所有条目都已迁走时才删键，
 *   键没删掉就说明还有数据没迁走，下次会再读一遍这个键。
 *
 * 清理「已迁标记」的时机：**先删老键，删成功后才清标记**。
 * 反过来（先清标记后删键）的话，removeItem 抛异常就会留下
 * 「老键还在但标记已清」的状态 —— 空串算「没迁过」，
 * 下一轮会把全部条目重写一遍，**每次重试都重复写且无上界**。
 *
 * 两层标记的定义都在 shared/games/constants.js（浏览器与 Node 共用的单一真相），
 * 本文件不再自己抄一份，避免两份常量各改各的导致 flag 检查静默失配。
 */

const {
  MIGRATION_FLAG,
  MIGRATION_DONE_PREFIX,
  MIGRATION_VERSION,
  MIGRATED_FROM,
  MIGRATION_ITEM_KEY,
  scoreMigrationItemKey
} = require("./constants.js")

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
  // 读到了但解析失败的老键（用户手改坏的数据）—— 必须原样留着，不能删
  out.broken = []
  // 确实存在于 storage 里的老键（哪怕解析不出内容）
  out.present = []
  if (!storage) return out

  /**
   * 安全解析一个键。
   * @param {string} key
   * @returns {object|null}
   */
  const readJson = function (key) {
    let raw = null
    try { raw = storage.getItem(key) } catch (e) { return null }
    if (raw === null || raw === undefined || raw === "") return null
    out.present.push(key)
    try {
      const v = JSON.parse(raw)
      if (v && typeof v === "object") return v
      out.broken.push(key)
      return null
    } catch (e) {
      out.broken.push(key)
      return null
    }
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
 *   failed:Array<object>, skipped:Array<string>, removed:boolean, removeFailed:Array<string>}>}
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
    // 被跳过的条目（老数据本身非法，写不进库 —— 比如 bestScore 是 Infinity）
    skipped: [],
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

  // 这一轮要迁的条目清单（先列出来，才能批量前置读标记）
  const plan = buildPlan(legacy, api, result)

  // 每个老键单独记账：条目 → 迁成功没有
  const perKey = {}

  /**
   * 登记一个「读到了的老键」。
   *
   * 即使这个键下面一个条目都注册不了（最高分非法、章节为空），
   * 也要登记 —— 否则键会永远留在 localStorage 里，flag 置位后再没机会清理。
   *
   * @param {string} legacyKey 老存储键
   * @param {boolean} parsed 是否成功解析（false = 用户手改坏的坏数据，必须留着）
   */
  const touchKey = function (legacyKey, parsed) {
    if (!perKey[legacyKey]) perKey[legacyKey] = { items: [], done: 0, total: 0, parsed: parsed }
    return perKey[legacyKey]
  }

  // 先把读到的老键都登记（坏的键也要登记 —— 坏键永远不删）
  Object.keys(plan.keys).forEach(function (legacyKey) {
    touchKey(legacyKey, plan.keys[legacyKey].parsed)
  })

  // 什么老数据都没有 —— 不置 flag。
  // （老键可能还有读不出来的坏数据，等人工处理；置了 flag 就再没机会）
  if (!plan.itemIds.length && !Object.keys(plan.keys).length) {
    return Promise.resolve(result)
  }

  // 批量前置读：把所有候选条目的「已迁标记」一次并发读回来。
  // 每个条目一次 HTTP 往返太慢（一个聚合键就十几个条目）。
  return Promise.all(plan.itemIds.map(function (itemId) {
    return Promise.resolve()
      .then(function () { return api.getMeta(MIGRATION_DONE_PREFIX + itemId) })
      .then(function (v) { return { id: itemId, done: v !== null && v !== undefined && v !== "" } })
      .catch(function () {
        // 标记读不到就当作「没迁过」—— 宁可多写一次，也不要静默跳过
        return { id: itemId, done: false }
      })
  })).then(function (marks) {
    const doneMap = {}
    marks.forEach(function (m) { doneMap[m.id] = m.done })

    const jobs = []

    // 逐条写入：标记命中的直接跳过（并计入该键的已迁计数）
    plan.items.forEach(function (item) {
      const bucket = perKey[item.legacyKey]
      if (doneMap[item.id]) {
        // 这条上一轮已经落库了 —— 不再写，计入「已迁」计数，
        // 这样该老键的「能不能删」判定才准。
        bucket.total += 1
        bucket.done += 1
        bucket.items.push({ id: item.id, done: true, skipped: false })
        return
      }
      if (item.skipped) {
        // 被跳过的条目（老数据本身非法，写不出去）——
        // 它计入 total 但不计入 done：
        // 「这个键能不能删」取决于「有没有没迁走的条目」，
        // 而这个最高分就是没迁走的 —— 删了它就静默消失了。
        bucket.items.push({ id: item.id, done: false, skipped: true })
        bucket.total += 1
        result.skipped.push(item.id)
        return
      }
      const rec = { id: item.id, done: false, skipped: false }
      bucket.items.push(rec)
      bucket.total += 1
      jobs.push(
        item.run().then(function () {
          rec.done = true
          bucket.done += 1
          // 立刻记「已迁」标记 —— 中途失败也能保证下次不重复写这一条。
          // 标记写失败会记进 result.failed（调用方要能看到）。
          return markDone(api, item.id, result)
        }).catch(function (err) {
          result.failed.push({ id: item.id, error: err && err.message ? err.message : String(err) })
        })
      )
    })

    // 逐条独立完成：一条失败不影响其它条（Promise.all 会整批 reject，不能用）
    return Promise.all(jobs.map(function (p) { return p.catch(function () { /* 已记录 */ }) }))
      .then(function () { return removeLegacyKeys(api, store, perKey, result) })
  })
}

/**
 * 把老数据整理成「这一轮要迁哪些条目」的清单。
 *
 * 分成两段：
 * - keys：读到了哪些老键（含解析失败的坏键 —— 坏键不能删）
 * - items：每个条目的 id / 所属键 / 写入动作 / 是否被跳过
 *
 * 这样标记可以一次性批量前置读，写入阶段就不必再读标记。
 *
 * @param {object} legacy readLegacyData 的结果
 * @param {object} api
 * @param {object} result 结果累加器
 * @returns {{keys:object, items:Array<object>, itemIds:Array<string>}}
 */
function buildPlan (legacy, api, result) {
  const keys = {}
  const items = []

  /**
   * 记一条待迁条目。
   * @param {string} legacyKey
   * @param {string} itemId
   * @param {Function} run 写入动作
   * @param {boolean} skipped 是否是被跳过的条目
   */
  const push = function (legacyKey, itemId, run, skipped) {
    items.push({ legacyKey: legacyKey, id: itemId, run: run, skipped: !!skipped })
  }

  /**
   * 登记一个读到的老键。
   * @param {string} legacyKey
   * @param {boolean} parsed
   */
  const markKey = function (legacyKey, parsed) {
    if (!keys[legacyKey]) { keys[legacyKey] = { parsed: parsed }; return }
    // 坏键优先 —— 一旦解析失败，它就永远不删
    if (!parsed) keys[legacyKey].parsed = false
  }

  /**
   * 把某游戏的最高分排进清单。
   *
   * 三种情况要分清：
   * - 没有 bestScore 字段：结构上就没有这份数据（match3 就是这样），
   *   不排条目 —— 排了会造成「永远迁不完」的假条目；
   * - bestScore 是 0：老游戏初始值 0，等于没玩过，不排条目；
   * - bestScore 存在但非法（Infinity / 非数字）：这是真实存在、
   *   却写不进库的数据 —— 记一条「跳过」条目，
   *   它计入 total 但不计入 done，这个键就不会被删，
   *   未迁走的最高分不会随键一起静默消失。
   *
   * @param {string} game
   * @param {object} data
   */
  const planBest = function (game, data) {
    if (data.bestScore === undefined || data.bestScore === null) return
    const best = Number(data.bestScore)
    if (best === 0) return
    // 条目标识：游戏名是稳定特征（用户改不了），用它做服务端去重的键
    // （用共享常量拼，服务端反推老行时拼的是同一个字符串）
    const itemKey = scoreMigrationItemKey(game)
    if (!Number.isFinite(best) || best < 0) {
      push(LEGACY_KEYS[game], itemKey, function () { return Promise.resolve() }, true)
      return
    }
    push(LEGACY_KEYS[game], itemKey, function () {
      return api.saveScore({
        game: game,
        score: best,
        durationMs: 0,
        // detail 里带上条目标识 → 服务端按 (game, itemKey) 幂等去重
        detail: { migrated: true, from: MIGRATED_FROM, itemKey: itemKey }
      }).then(function () { result.scores += 1 })
    })
  }

  if (legacy.snake) {
    planBest("snake", legacy.snake)
  }
  if (legacy.game2048) {
    planBest("game2048", legacy.game2048)
  }
  if (legacy.sudoku) {
    planBest("sudoku", legacy.sudoku)
    const chapters = Array.isArray(legacy.sudoku.chapters) ? legacy.sudoku.chapters : []
    chapters.forEach(function (ch, index) {
      if (!ch || ch.id === undefined || ch.id === null) return
      // 条目标识用**章节在源数据里的序号**（c1/c2/...），
      // 不用章节自身的 id —— id 是用户能改的，改了去重就失效了。
      // 序号是结构特征，改 id 不会改序号。
      const itemKey = "progress:sudoku:c" + (index + 1)
      push(LEGACY_KEYS.sudoku, itemKey, function () {
        return api.saveProgress("sudoku", "chapter:" + ch.id, {
          unlocked: !!ch.unlocked,
          stars: ch.stars || {}
        }).then(function () { result.progress += 1 })
      })
    })
  }
  if (legacy.match3) {
    // match3 的老结构里通常没有 bestScore 字段（见 shared/games/storage.js），
    // 只有 chapters。这里仍然读一下 bestScore —— 读到了就迁，
    // 读不到就记一条跳过条目（不阻塞别的键）。
    planBest("match3", legacy.match3)
    const chapters = legacy.match3.chapters || {}
    Object.keys(chapters).forEach(function (id, index) {
      // 同上：条目标识用键在源数据里的序号，不用户可改的章节 id
      const itemKey = "progress:match3:c" + (index + 1)
      push(LEGACY_KEYS.match3, itemKey, function () {
        return api.saveProgress("match3", "chapter:" + id, chapters[id])
          .then(function () { result.progress += 1 })
      })
    })
  }
  if (legacy.achievements && legacy.achievements.length) {
    legacy.achievements.forEach(function (a) {
      if (!a || !a.id) return
      const itemKey = "achievement:" + a.id
      push(LEGACY_KEYS.achievements, itemKey, function () {
        return api.unlockAchievement(a.id).then(function () { result.achievements += 1 })
      })
    })
  }

  // 所有「确实存在于 storage 里」的老键都登记 ——
  // 包括一个子条目都注册不出来的键（比如 games_match3 = {chapters:{}}）。
  // 不登记的话它永远删不掉，flag 置位后再没机会清理。
  if (legacy.present && legacy.present.length) {
    legacy.present.forEach(function (key) { markKey(key, true) })
  }

  // 解析失败的老键：登记成「坏键」—— 它们永远不删，但要报给调用方
  if (legacy.broken && legacy.broken.length) {
    legacy.broken.forEach(function (key) { markKey(key, false) })
  }

  return {
    keys: keys,
    items: items,
    itemIds: items.map(function (i) { return i.id })
  }
}

/**
 * 标记某个条目已迁成功。
 *
 * 标记写失败**必须让调用方看见** —— 之前这里静默吞错，
 * 调用方完全看不到「这一条下一轮会被重写」。
 * 现在：标记写失败 → 记进 result.failed。
 *
 * 为什么标记写失败还算「失败」而数据已经落库了不算：
 * 条目已经落库（数据没丢），但下一轮会把它再写一遍。
 * 有服务端去重兜底（第三层幂等），重写也不会产生重复行 ——
 * 但这一轮的幂等标记确实没落上，记下来让调用方知道「精度降了一档」。
 *
 * @param {object} api
 * @param {string} itemId 条目标识
 * @param {object} result 结果累加器
 * @returns {Promise<void>}
 */
function markDone (api, itemId, result) {
  return Promise.resolve()
    .then(function () { return api.setMeta(MIGRATION_DONE_PREFIX + itemId, "1") })
    .then(function () { return undefined })
    .catch(function (err) {
      // 标记写失败：记进 failed（调用方要能看到，不能静默吞掉）
      if (result) {
        result.failed.push({
          id: "mark:" + itemId,
          error: err && err.message ? err.message : String(err)
        })
      }
    })
}

/**
 * 删老键。
 *
 * 只删「确实读到并迁过」且「没有未迁走的条目」的键 ——
 * 解析失败的老键（用户手改坏的数据）必须留着，不能静默清空。
 *
 * 顺序很重要：**先删老键，删成功后才清这一键的「已迁」标记**。
 *
 * 反过来（先清标记后删键）的话：removeItem 抛异常 → 老键还在 localStorage，
 * 但它的「已迁」标记已被清成 ""（读标记时空串算「没迁过」）
 * → 下一轮全部条目重写 → **每次重试都重复写，且无上界**。
 * 所以：删失败的键，**保留**它的标记（下一轮读到标记会跳过写入，不重复写）。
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
    // 解析失败的键永远不删
    if (!rec.parsed) return
    // 零条目的键（读到了但没东西可迁）没有未迁走的数据，可以删
    if (rec.total === 0) { removable.push(legacyKey); return }
    if (rec.done === rec.total) removable.push(legacyKey)
  })

  // 第一步：删老键。删成功的键才进入「清标记」名单。
  const cleaned = []
  removable.forEach(function (legacyKey) {
    try {
      store.removeItem(legacyKey)
      // 删成功了 → 这个键的标记可以清（老键没了，标记也没用了）
      cleaned.push(legacyKey)
    } catch (e) {
      // 删不掉要让调用方知道，不能静默吞掉。
      // 标记**保留** —— 下一轮读到标记会跳过写入，不会重复写这一条。
      result.removeFailed.push(legacyKey)
    }
  })
  result.removed = result.removeFailed.length === 0

  // 第二步：清「已迁」标记（只清第一步删成功的键）
  const cleanups = cleaned.reduce(function (list, legacyKey) {
    perKey[legacyKey].items.forEach(function (item) {
      list.push(Promise.resolve()
        .then(function () { return api.setMeta(MIGRATION_DONE_PREFIX + item.id, "") })
        .catch(function () { /* 清理标记失败不影响结果 */ }))
    })
    return list
  }, [])

  return Promise.all(cleanups).then(function () {
    // 全迁完且老键都删干净了，才置整体迁移标记。
    // 有被跳过的条目（老数据本身非法）说明还有没迁走的数据 ——
    // 置了 flag 就再没机会补迁了，所以也不能置。
    const allDone = result.failed.length === 0 &&
      result.skipped.length === 0 &&
      result.removeFailed.length === 0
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
  MIGRATION_DONE_PREFIX: MIGRATION_DONE_PREFIX,
  MIGRATED_FROM: MIGRATED_FROM,
  MIGRATION_ITEM_KEY: MIGRATION_ITEM_KEY
}
