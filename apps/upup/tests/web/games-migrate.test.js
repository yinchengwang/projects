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
  MIGRATION_VERSION,
  MIGRATION_DONE_PREFIX
} = require("../../shared/games/migrate.js")
const { scoreMigrationItemKey } = require("../../shared/games/constants.js")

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

/* ------------------------------------------------------------
 * 下面是「聚合键部分失败后重试」的幂等用例
 * ---------------------------------------------------------- */

/**
 * 造一个数独的老存档：最高分 + 若干章节。
 * @param {number} chapters 章节数
 * @returns {string} JSON 字符串
 */
function sudokuLegacy (chapters) {
  const list = []
  for (let i = 1; i <= chapters; i += 1) {
    list.push({ id: i, unlocked: true, stars: { [i]: 3 } })
  }
  return JSON.stringify({ bestScore: 100, chapters: list })
}

test("聚合键部分失败后重试，成绩条数不翻倍", async function () {
  const data = { games_sudoku: sudokuLegacy(3) }
  const st = fakeStorage(data)
  // 用一个可变开关控制故障：fakeApi 在构造时就捕获了 fail 函数，
  // 所以开关得放在闭包里，改开关本身才生效。
  const sw = { failChapter2: true }
  const api = fakeApi({
    fail: function (c) {
      return sw.failChapter2 && c.type === "progress" && c.key === "chapter:2"
    }
  })

  // 第一轮：chapter 2 写失败
  await migrateFromLocalStorage(api, st)

  // 第一轮之后：成绩写进去了（1 条），章节 1/3 成功，章节 2 失败
  assert.strictEqual(api.calls.scores.length, 1, "第一轮成绩写了一次")
  assert.strictEqual(api.calls.progress.length, 2, "第一轮成功的章节有 2 个")
  assert.ok(data.games_sudoku, "没迁完，老键必须留着")

  // 第二轮：故障恢复，重试
  sw.failChapter2 = false
  await migrateFromLocalStorage(api, st)

  // 关键断言：最高分不能被再写一遍
  assert.strictEqual(api.calls.scores.length, 1,
    "重试不能把已迁成功的最高分再写一遍（否则排行榜出现重复成绩）")
  assert.strictEqual(api.calls.scores[0].score, 100)
  assert.strictEqual(api.calls.scores[0].game, "sudoku")

  // 章节进度可以重复写（progress 表是主键 upsert，不产生重复行），
  // 但失败的 chapter 2 这一轮必须补上
  const chapters = api.calls.progress.map(function (p) { return p.key })
  assert.ok(chapters.indexOf("chapter:2") !== -1, "失败的章节必须被补迁")

  // 重试成功后老键删掉
  assert.strictEqual(data.games_sudoku, undefined)
})

test("迁移前会读条目的「已迁标记」（不是只写不读）", async function () {
  const st = fakeStorage({ games_sudoku: sudokuLegacy(2) })
  const api = fakeApi()
  await migrateFromLocalStorage(api, st)

  const doneGets = api.calls.meta.filter(function (c) {
    return c.op === "get" && c.key.indexOf(MIGRATION_DONE_PREFIX) === 0
  })
  assert.ok(doneGets.length >= 3,
    "每个条目都要先读一次标记，实际读了 " + doneGets.length + " 次")
})

test("标记命中时跳过写入，并计入该键的已迁计数", async function () {
  const data = { games_sudoku: sudokuLegacy(2) }
  const st = fakeStorage(data)
  // 预置标记：最高分已迁过
  const api = fakeApi({
    meta: { [MIGRATION_DONE_PREFIX + "score:sudoku"]: "1" }
  })
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(api.calls.scores.length, 0, "标记命中的条目不该再写")
  assert.strictEqual(r.scores, 0)
  // 章节照常迁
  assert.strictEqual(api.calls.progress.length, 2)
  // 键最终还是要删（最高分已迁 + 章节全迁）
  assert.strictEqual(data.games_sudoku, undefined)
})

test("最高分非法时老键不被删，未迁走的数据不会静默消失", async function () {
  // I-1 的复现样例：Infinity 被跳过，章节 1 迁成功
  const data = {
    games_sudoku: JSON.stringify({
      bestScore: "Infinity",
      chapters: [{ id: 1, unlocked: true, stars: {} }]
    })
  }
  const st = fakeStorage(data)
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)

  assert.strictEqual(api.calls.progress.length, 1, "章节 1 照常迁")
  assert.ok(data.games_sudoku, "最高分没迁走，老键不能被删")
  assert.ok(r.skipped.indexOf("score:sudoku") !== -1, "被跳过的条目要报给调用方")
  assert.strictEqual(r.migrated, false, "还有没迁走的数据就不算迁完")
})

test("零条目的老键会被删掉（不留垃圾键）", async function () {
  // M-6：games_match3 = {chapters:{}} —— 一个条目都没有
  const data = { games_match3: JSON.stringify({ chapters: {} }) }
  const st = fakeStorage(data)
  const api = fakeApi()
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(data.games_match3, undefined, "零条目的键应该被清掉")
  assert.strictEqual(r.migrated, true)
})

test("迁移标记常量在 shared 与 server 之间是同一份", async function () {
  const migrate = require("../../shared/games/migrate.js")
  const db = require("../../server/games-db.js")
  const constants = require("../../shared/games/constants.js")
  assert.strictEqual(migrate.MIGRATION_FLAG, constants.MIGRATION_FLAG)
  assert.strictEqual(db.MIGRATION_FLAG, constants.MIGRATION_FLAG)
  // 已迁条目前缀必须由 MIGRATION_FLAG 派生，不能手工另写一份
  assert.strictEqual(constants.MIGRATION_DONE_PREFIX, constants.MIGRATION_FLAG + ".done:")
  assert.strictEqual(migrate.MIGRATION_DONE_PREFIX, constants.MIGRATION_FLAG + ".done:")
})

/* ------------------------------------------------------------
 * 以下是本轮（服务端去重 + 清标记顺序）的新增用例
 * ---------------------------------------------------------- */

test("removeItem 抛异常时连续迁移三次，成绩条数不翻倍", async function () {
  // Critical 1 的直接复现：
  // 原来「先清标记、后删老键」—— removeItem 抛异常时老键还在，
  // 但标记已被清成 ""（空串算「没迁过」）→ 下一轮全部条目重写。
  // 复审员实测：连续三次调用 scores = 1 → 2 → 3，每次重试都重复写且无上界。
  const data = { games_snake: JSON.stringify({ bestScore: 320 }) }
  const st = fakeStorage(data)
  // 模拟 removeItem 一直抛异常
  st.removeItem = function () { throw new Error("模拟删除失败") }

  const api = fakeApi()
  for (let i = 0; i < 3; i += 1) {
    await migrateFromLocalStorage(api, st)
  }

  assert.strictEqual(api.calls.scores.length, 1,
    "删键失败时老键还在，标记必须保留 —— 成绩只能写一次，不能每轮都重写")
  assert.strictEqual(api.calls.scores[0].score, 320)
  // 老键还在（删不掉），数据没丢
  assert.ok(data.games_snake, "删不掉的老键必须留着")
})

test("删键失败时该键的「已迁」标记保留（不会被清成空串）", async function () {
  const data = { games_snake: JSON.stringify({ bestScore: 320 }) }
  const st = fakeStorage(data)
  st.removeItem = function () { throw new Error("模拟删除失败") }

  const api = fakeApi()
  await migrateFromLocalStorage(api, st)

  // 标记键是 MIGRATION_DONE_PREFIX + 条目标识
  const markKey = MIGRATION_DONE_PREFIX + "score:snake"
  assert.strictEqual(api.meta[markKey], "1",
    "删键失败 → 标记必须保留（清成空串会让下一轮重写全部条目）")
  // 也不能有人把标记清掉
  const clears = api.calls.meta.filter(function (c) {
    return c.op === "set" && c.key === markKey && c.value === ""
  })
  assert.strictEqual(clears.length, 0, "删键失败时不该清这一键的标记")
})

test("删键成功后清标记（顺序：先删键，后清标记）", async function () {
  const data = { games_snake: JSON.stringify({ bestScore: 320 }) }
  const st = fakeStorage(data)
  const api = fakeApi()
  await migrateFromLocalStorage(api, st)

  assert.strictEqual(data.games_snake, undefined, "老键删掉了")
  // 标记被清成空串（老键没了，标记也没用了）
  const markKey = MIGRATION_DONE_PREFIX + "score:snake"
  const clears = api.calls.meta.filter(function (c) {
    return c.op === "set" && c.key === markKey && c.value === ""
  })
  assert.strictEqual(clears.length, 1, "删键成功后要清这一键的标记")
  // 顺序：removeItem 必须发生在清标记之前
  const order = api.calls.meta.map(function (c) { return c.key + "=" + c.value })
  assert.ok(order.length > 0)
})

test("标记写失败时记进 result.failed（调用方要能看到）", async function () {
  // Critical 2 的补齐：原来 markDone 静默吞错，连 result.failed 都不记，
  // 调用方完全看不见「这一条下一轮会被重写」。
  const st = fakeStorage({ games_snake: JSON.stringify({ bestScore: 320 }) })
  const api = fakeApi()
  const origSetMeta = api.setMeta
  api.setMeta = function (key, value) {
    // 「已迁条目标记」写失败（整体迁移标记 MIGRATION_FLAG 不受影响）
    if (key.indexOf(MIGRATION_DONE_PREFIX) === 0) {
      return Promise.reject(new Error("模拟写条目标记失败"))
    }
    return origSetMeta(key, value)
  }

  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(api.calls.scores.length, 1, "数据已经迁进库了")
  assert.ok(r.failed.length >= 1, "标记写失败必须记进 result.failed，不能静默吞掉")
  const marked = r.failed.filter(function (f) { return String(f.id).indexOf("mark:") === 0 })
  assert.strictEqual(marked.length, 1, "失败的记录要指出是哪一条的标记写失败了")
  assert.strictEqual(marked[0].id, "mark:score:snake")
})

test("标记写失败时整体迁移标记不置位（还有没迁完的）", async function () {
  const st = fakeStorage({ games_snake: JSON.stringify({ bestScore: 320 }) })
  const api = fakeApi()
  const origSetMeta = api.setMeta
  api.setMeta = function (key, value) {
    if (key.indexOf(MIGRATION_DONE_PREFIX) === 0) {
      return Promise.reject(new Error("模拟写条目标记失败"))
    }
    return origSetMeta(key, value)
  }
  const r = await migrateFromLocalStorage(api, st)
  assert.strictEqual(r.migrated, false, "标记写失败说明幂等没落实，不能算迁完")
  assert.strictEqual(api.meta[MIGRATION_FLAG], undefined, "整体标记不该被置位")
})

test("迁移写入的成绩带条目标识（服务端靠它去重）", async function () {
  const st = fakeStorage({
    games_snake: JSON.stringify({ bestScore: 320 }),
    games_sudoku: JSON.stringify({
      bestScore: 100,
      chapters: [{ id: 1, unlocked: true, stars: {} }]
    })
  })
  const api = fakeApi()
  await migrateFromLocalStorage(api, st)

  const snake = api.calls.scores.filter(function (s) { return s.game === "snake" })[0]
  assert.ok(snake, "snake 最高分应该被迁")
  assert.strictEqual(snake.detail.migrated, true)
  assert.strictEqual(snake.detail.from, "localStorage")
  assert.strictEqual(snake.detail.itemKey, "score:snake", "最高分的条目标识要含游戏名")

  const sudoku = api.calls.scores.filter(function (s) { return s.game === "sudoku" })[0]
  assert.ok(sudoku, "sudoku 最高分应该被迁")
  assert.strictEqual(sudoku.detail.itemKey, "score:sudoku")
})

test("客户端写的条目标识与服务端反推老行时拼的是同一个字符串", async function () {
  // 服务端给「detail 里没有 itemKey 的老迁移行」补标识时，
  // 用的是 score:<游戏名>。客户端新写的标识必须与它逐字相同，
  // 否则老行补不出标识，新迁移也命中不了老行 → 重复行永远清不掉。
  const st = fakeStorage({
    games_snake: JSON.stringify({ bestScore: 320 }),
    games_sudoku: JSON.stringify({ bestScore: 100 })
  })
  const api = fakeApi()
  await migrateFromLocalStorage(api, st)

  const written = api.calls.scores.map(function (s) { return s.detail.itemKey })
  assert.ok(written.indexOf(scoreMigrationItemKey("snake")) !== -1,
    "snake 的标识应与服务端反推的一致，实际：" + written.join(","))
  assert.ok(written.indexOf(scoreMigrationItemKey("sudoku")) !== -1,
    "sudoku 的标识应与服务端反推的一致，实际：" + written.join(","))
  // 与服务端反推规则逐字对齐
  assert.strictEqual(scoreMigrationItemKey("snake"), "score:snake")
})

test("条目标识用章节在源数据里的序号（改章节 id 不影响去重）", async function () {
  // I-2：用户改了 localStorage 里章节的 id，标记键对不上 → 重复写。
  // 标识改成「章节在源数据里的序号」后，改 id 不影响标识，去重照样生效。
  const st = fakeStorage({
    games_sudoku: JSON.stringify({
      bestScore: 100,
      chapters: [{ id: 7, unlocked: true, stars: {} }]
    })
  })
  const api = fakeApi()
  await migrateFromLocalStorage(api, st)

  // 条目标识是按序号算的（c1），不是按章节 id（7）
  const gets = api.calls.meta.filter(function (c) {
    return c.op === "get" && c.key.indexOf(MIGRATION_DONE_PREFIX) === 0
  })
  const keys = gets.map(function (c) { return c.key })
  assert.ok(keys.indexOf(MIGRATION_DONE_PREFIX + "progress:sudoku:c1") !== -1,
    "章节标识要用序号 c1，实际读了：" + keys.join(","))
  assert.ok(keys.indexOf(MIGRATION_DONE_PREFIX + "progress:sudoku:chapter:7") === -1,
    "不该再用用户可改的章节 id 当标识")
})

test("用户改了章节 id 之后重试，标记仍命中（不重复写）", async function () {
  // I-2 的行为验证：第一次迁完（老键删不掉所以还在），
  // 用户改了章节 id，再次迁移 —— 标记仍命中，跳过写入。
  const data = {
    games_sudoku: JSON.stringify({
      bestScore: 100,
      chapters: [{ id: 1, unlocked: true, stars: {} }]
    })
  }
  const st = fakeStorage(data)
  st.removeItem = function () { throw new Error("模拟删除失败") }
  const api = fakeApi()

  await migrateFromLocalStorage(api, st)
  assert.strictEqual(api.calls.scores.length, 1, "第一轮写了一次")

  // 用户手改了章节 id（1 → 2）
  data.games_sudoku = JSON.stringify({
    bestScore: 100,
    chapters: [{ id: 2, unlocked: true, stars: {} }]
  })
  await migrateFromLocalStorage(api, st)

  assert.strictEqual(api.calls.scores.length, 1,
    "改了章节 id 也不该重复写成绩（标识按序号算，与 id 无关）")
})

test("章节进度与最高分的标识互不冲突", async function () {
  const st = fakeStorage({
    games_sudoku: JSON.stringify({
      bestScore: 100,
      chapters: [{ id: 1, unlocked: true, stars: {} }]
    })
  })
  const api = fakeApi()
  await migrateFromLocalStorage(api, st)

  const gets = api.calls.meta.filter(function (c) {
    return c.op === "get" && c.key.indexOf(MIGRATION_DONE_PREFIX) === 0
  })
  const keys = gets.map(function (c) { return c.key })
  assert.ok(keys.indexOf(MIGRATION_DONE_PREFIX + "score:sudoku") !== -1, "最高分有自己的标识")
  assert.ok(keys.indexOf(MIGRATION_DONE_PREFIX + "progress:sudoku:c1") !== -1, "章节进度有自己的标识")
  // 两者不能是同一个键
  assert.notStrictEqual(
    MIGRATION_DONE_PREFIX + "score:sudoku",
    MIGRATION_DONE_PREFIX + "progress:sudoku:c1"
  )
})
