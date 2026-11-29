"use strict"
/**
 * games-db.js —— 游戏数据持久化（SQLite）
 *
 * 用 Node 24 内置的 node:sqlite，零第三方依赖。
 *
 * 数据库路径：环境变量 GAMES_DB_PATH 优先，默认 apps/web/data/games.db
 * （开发）。安装后由启动器指向 %LOCALAPPDATA%\WorkbenchApp\games.db。
 */

const fs = require("node:fs")
const path = require("node:path")
const { DatabaseSync } = require("node:sqlite")

const { HttpError } = require("./router.js")

// 迁移标记的单一真相在 shared/games/constants.js ——
// shared/ 是浏览器安全的纯 JS，不含 node:sqlite，所以 server/ 引 shared/ 是安全的。
// （反过来 shared/ 引 server/ 才会把服务端代码打进浏览器包。）
const {
  MIGRATION_FLAG,
  META_VALUE_MAX_LENGTH,
  isAllowedMetaKey
} = require("../shared/games/constants.js")

/** 建表语句 */
const SCHEMA = `
CREATE TABLE IF NOT EXISTS scores (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  game        TEXT    NOT NULL,
  score       INTEGER NOT NULL,
  level       INTEGER,
  duration_ms INTEGER NOT NULL DEFAULT 0,
  steps       INTEGER,
  hints       INTEGER,
  detail      TEXT,
  played_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scores_game_score ON scores(game, score DESC);
CREATE INDEX IF NOT EXISTS idx_scores_played_at ON scores(played_at DESC);

CREATE TABLE IF NOT EXISTS progress (
  game       TEXT NOT NULL,
  key        TEXT NOT NULL,
  value      TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (game, key)
);

CREATE TABLE IF NOT EXISTS achievements (
  id          TEXT PRIMARY KEY,
  unlocked_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
`

/**
 * 算出数据库文件路径。
 * @returns {string}
 */
function defaultDbPath () {
  if (process.env.GAMES_DB_PATH) return process.env.GAMES_DB_PATH
  return path.resolve(__dirname, "..", "data", "games.db")
}

/**
 * 打开数据库（文件不存在则建）。
 * @param {string} [dbPath]
 * @returns {object} 带各查询方法的句柄
 */
function openDb (dbPath) {
  const file = dbPath || defaultDbPath()
  const dir = path.dirname(file)
  if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true })

  const db = new DatabaseSync(file)
  db.exec("PRAGMA journal_mode = WAL")
  db.exec("PRAGMA foreign_keys = ON")
  db.exec(SCHEMA)

  /**
   * 把数据库行转成对外对象。
   * @param {object} row
   * @returns {object}
   */
  function toScore (row) {
    // detail 列存了非法 JSON 时回退 null，避免整个查询抛异常
    let detail = null
    if (row.detail) {
      try { detail = JSON.parse(row.detail) } catch (e) { detail = null }
    }
    return {
      id: row.id,
      game: row.game,
      score: row.score,
      level: row.level,
      durationMs: row.duration_ms,
      steps: row.steps,
      hints: row.hints,
      detail: detail,
      playedAt: row.played_at
    }
  }

  return {
    path: file,

    /**
     * 写入一局成绩。
     * @param {object} rec
     * @returns {{id:number, score:number, rank:number, isBest:boolean}}
     */
    insertScore: function (rec) {
      const r = rec || {}
      const game = String(r.game || "")
      const score = Math.max(0, Math.round(Number(r.score) || 0))
      const now = Date.now()
      const info = db.prepare(
        "INSERT INTO scores (game, score, level, duration_ms, steps, hints, detail, played_at) " +
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
      ).run(
        game,
        score,
        r.level === undefined || r.level === null ? null : Number(r.level),
        Math.max(0, Math.round(Number(r.durationMs) || 0)),
        r.steps === undefined || r.steps === null ? null : Number(r.steps),
        r.hints === undefined || r.hints === null ? null : Number(r.hints),
        r.detail ? JSON.stringify(r.detail) : null,
        now
      )

      const id = Number(info.lastInsertRowid)
      const bestRow = db.prepare("SELECT MAX(score) AS best FROM scores WHERE game = ?").get(game)
      const best = bestRow && bestRow.best !== null ? Number(bestRow.best) : 0
      const better = db.prepare(
        "SELECT COUNT(*) AS n FROM scores WHERE game = ? AND score > ?"
      ).get(game, score)
      const rank = (better ? Number(better.n) : 0) + 1

      return { id: id, score: score, rank: rank, isBest: score >= best }
    },

    /**
     * 排行榜：按分数倒序。
     * @param {string} game
     * @param {number} [limit]
     * @returns {Array<object>}
     */
    getScores: function (game, limit) {
      const lim = Math.max(1, Math.min(500, Number(limit) || 20))
      const rows = db.prepare(
        "SELECT * FROM scores WHERE game = ? ORDER BY score DESC, played_at ASC LIMIT ?"
      ).all(String(game), lim)
      return rows.map(toScore)
    },

    /**
     * 个人统计。
     * @param {string} game
     * @returns {{game:string, best:number, plays:number, avg:number, rank:number}}
     */
    getStats: function (game) {
      const g = String(game)
      const row = db.prepare(
        "SELECT MAX(score) AS best, COUNT(*) AS plays, AVG(score) AS avg FROM scores WHERE game = ?"
      ).get(g)
      const best = row && row.best !== null ? Number(row.best) : 0
      const plays = row ? Number(row.plays) : 0
      const avg = row && row.avg !== null ? Math.round(Number(row.avg)) : 0
      const better = db.prepare(
        "SELECT COUNT(*) AS n FROM scores WHERE game = ? AND score > ?"
      ).get(g, best)
      return {
        game: g,
        best: best,
        plays: plays,
        avg: avg,
        rank: (better ? Number(better.n) : 0) + 1
      }
    },

    /**
     * 历史记录：按时间倒序。
     * @param {{game?:string, from?:number, to?:number, limit?:number}} opts
     * @returns {Array<object>}
     */
    getHistory: function (opts) {
      const o = opts || {}
      const lim = Math.max(1, Math.min(1000, Number(o.limit) || 100))
      const where = []
      const params = []
      if (o.game) { where.push("game = ?"); params.push(String(o.game)) }
      // 显式判断，避免 from/to 为 0 时被当成「未传」而静默忽略
      if (o.from !== undefined && o.from !== null) {
        where.push("played_at >= ?")
        params.push(Number(o.from))
      }
      if (o.to !== undefined && o.to !== null) {
        where.push("played_at <= ?")
        params.push(Number(o.to))
      }
      const sql = "SELECT * FROM scores" +
        (where.length ? " WHERE " + where.join(" AND ") : "") +
        " ORDER BY played_at DESC LIMIT ?"
      params.push(lim)
      const stmt = db.prepare(sql)
      const rows = stmt.all.apply(stmt, params)
      return rows.map(toScore)
    },

    /**
     * 读关卡进度。
     * @param {string} game
     * @returns {object} key → value
     */
    getProgress: function (game) {
      const rows = db.prepare("SELECT key, value FROM progress WHERE game = ?").all(String(game))
      const out = {}
      rows.forEach(function (r) {
        try { out[r.key] = JSON.parse(r.value) } catch (e) { out[r.key] = null }
      })
      return out
    },

    /**
     * 写关卡进度。
     * @param {string} game
     * @param {string} key
     * @param {*} value
     * @returns {boolean}
     */
    setProgress: function (game, key, value) {
      db.prepare(
        "INSERT INTO progress (game, key, value, updated_at) VALUES (?, ?, ?, ?) " +
        "ON CONFLICT(game, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
      ).run(String(game), String(key), JSON.stringify(value), Date.now())
      return true
    },

    /**
     * 读已解锁成就。
     * @returns {Array<{id:string, unlockedAt:number}>}
     */
    getAchievements: function () {
      return db.prepare("SELECT id, unlocked_at FROM achievements ORDER BY unlocked_at ASC")
        .all()
        .map(function (r) { return { id: r.id, unlockedAt: Number(r.unlocked_at) } })
    },

    /**
     * 解锁成就（已解锁则返回 false）。
     * @param {string} id
     * @returns {boolean} 本次是否新解锁
     */
    unlockAchievement: function (id) {
      const key = String(id)
      const exists = db.prepare("SELECT id FROM achievements WHERE id = ?").get(key)
      if (exists) return false
      db.prepare("INSERT INTO achievements (id, unlocked_at) VALUES (?, ?)").run(key, Date.now())
      return true
    },

    /**
     * 读 meta。
     * @param {string} key
     * @returns {string|null}
     */
    getMeta: function (key) {
      const row = db.prepare("SELECT value FROM meta WHERE key = ?").get(String(key))
      return row ? row.value : null
    },

    /**
     * 写 meta。
     * @param {string} key
     * @param {string} value
     * @returns {boolean}
     */
    setMeta: function (key, value) {
      db.prepare(
        "INSERT INTO meta (key, value) VALUES (?, ?) " +
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
      ).run(String(key), String(value))
      return true
    },

    /**
     * 各游戏汇总。
     * @returns {object} game → {best, plays, avg}
     */
    getOverview: function () {
      const rows = db.prepare(
        "SELECT game, MAX(score) AS best, COUNT(*) AS plays, AVG(score) AS avg FROM scores GROUP BY game"
      ).all()
      const out = {}
      rows.forEach(function (r) {
        out[r.game] = {
          best: Number(r.best) || 0,
          plays: Number(r.plays) || 0,
          avg: r.avg !== null ? Math.round(Number(r.avg)) : 0
        }
      })
      return out
    },

    /** 关掉数据库 */
    close: function () { db.close() }
  }
}

/** 注册 11 个游戏接口（9 个业务接口 + 2 个 meta 接口）
 *
 * @param {object} router 路由表
 * @param {Function} sendJson 发 JSON 响应
 * @param {object|Function} dbOrProvider 数据库句柄，或返回句柄的函数
 *   （传函数实现懒加载：第一次真正用到游戏接口时才开库）
 */
function registerGamesRoutes (router, sendJson, dbOrProvider) {
  const { readJsonBody } = require("./body.js")

  /**
   * 拿到数据库句柄。
   * 传函数时由它负责懒加载（可能抛错 → 接口 500）；
   * 传句柄时直接用。
   * @returns {object}
   */
  function getDb () {
    if (typeof dbOrProvider === "function") return dbOrProvider()
    return dbOrProvider
  }

  function needGame (body) {
    const game = String(body.game || "").trim()
    if (!game) throw new HttpError(400, "缺少 game 字段")
    return game
  }

  /**
   * 校验「必须是非负有限数」的字段。
   *
   * 规则（写接口的对外契约）：
   * - 允许数字，或能转成数字的字符串（如 "250"）
   * - 缺失时按 0 处理（未提供不算错）
   * - 转不成数字、NaN、Infinity、负数 → 400
   *
   * 负数直接拒绝而不是夹到 0：分数负了说明前端算错了，
   * 静默写成 0 分会造出一条「榜首」记录（isBest / rank 都会骗人）。
   *
   * @param {*} raw 原始值
   * @param {string} name 字段名（错误提示用）
   * @param {boolean} required 是否必填
   * @returns {number}
   */
  function needNumber (raw, name, required) {
    if (raw === undefined || raw === null || raw === "") {
      if (required) throw new HttpError(400, "缺少 " + name + " 字段")
      return 0
    }
    if (typeof raw !== "number" && typeof raw !== "string") {
      throw new HttpError(400, name + " 必须是数字")
    }
    const n = Number(raw)
    if (!Number.isFinite(n)) throw new HttpError(400, name + " 必须是有限数字")
    if (n < 0) throw new HttpError(400, name + " 不能为负数")
    return n
  }

  router.add("GET", "/api/games/scores", function (req, res, params, query) {
    const game = String(query.get("game") || "")
    if (!game) { sendJson(res, 400, { ok: false, error: "缺少 game 参数" }); return }
    const limit = Number(query.get("limit") || 20)
    sendJson(res, 200, { ok: true, scores: getDb().getScores(game, limit) })
  })

  router.add("GET", "/api/games/scores/stats", function (req, res, params, query) {
    const game = String(query.get("game") || "")
    if (!game) { sendJson(res, 400, { ok: false, error: "缺少 game 参数" }); return }
    sendJson(res, 200, { ok: true, stats: getDb().getStats(game) })
  })

  router.add("GET", "/api/games/history", function (req, res, params, query) {
    const opts = {
      game: query.get("game") || undefined,
      from: query.get("from") ? Number(query.get("from")) : undefined,
      to: query.get("to") ? Number(query.get("to")) : undefined,
      limit: query.get("limit") ? Number(query.get("limit")) : undefined
    }
    sendJson(res, 200, { ok: true, history: getDb().getHistory(opts) })
  })

  router.add("POST", "/api/games/scores", function (req, res) {
    readJsonBody(req).then(function (body) {
      const game = needGame(body)
      // score 必填：缺失或非法都要 400，不能让数据层静默写成 0 分
      const score = needNumber(body.score, "score", true)
      const rec = {
        game: game,
        score: score,
        level: body.level,
        durationMs: needNumber(body.durationMs, "durationMs", false),
        steps: body.steps,
        hints: body.hints,
        detail: body.detail
      }
      const r = getDb().insertScore(rec)
      sendJson(res, 200, {
        ok: true, id: r.id, rank: r.rank, isBest: r.isBest, score: r.score
      })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "写入成绩失败" })
    })
  })

  router.add("GET", "/api/games/progress", function (req, res, params, query) {
    const game = String(query.get("game") || "")
    if (!game) { sendJson(res, 400, { ok: false, error: "缺少 game 参数" }); return }
    sendJson(res, 200, { ok: true, progress: getDb().getProgress(game) })
  })

  router.add("POST", "/api/games/progress", function (req, res) {
    readJsonBody(req).then(function (body) {
      const game = needGame(body)
      const key = String(body.key || "").trim()
      if (!key) throw new HttpError(400, "缺少 key 字段")
      getDb().setProgress(game, key, body.value === undefined ? null : body.value)
      sendJson(res, 200, { ok: true })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "写入进度失败" })
    })
  })

  router.add("GET", "/api/games/achievements", function (req, res) {
    sendJson(res, 200, { ok: true, achievements: getDb().getAchievements() })
  })

  router.add("POST", "/api/games/achievements", function (req, res) {
    readJsonBody(req).then(function (body) {
      const id = String(body.id || "").trim()
      if (!id) throw new HttpError(400, "缺少 id 字段")
      sendJson(res, 200, { ok: true, unlocked: getDb().unlockAchievement(id) })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "解锁成就失败" })
    })
  })

  router.add("GET", "/api/games/overview", function (req, res) {
    sendJson(res, 200, { ok: true, overview: getDb().getOverview() })
  })

  // meta 接口：给迁移做幂等标记用（标记本身也在库里，读写都走同一个库）
  router.add("GET", "/api/games/meta", function (req, res, params, query) {
    const key = String(query.get("key") || "")
    if (!key) { sendJson(res, 400, { ok: false, error: "缺少 key 参数" }); return }
    // 键名白名单：只放行迁移标记本身和它的「已迁条目」前缀。
    // 不加白名单的话，一个 POST 就能把整体迁移标记永久关掉
    // （用户的老存档再也迁不进库）。
    if (!isAllowedMetaKey(key)) {
      sendJson(res, 400, { ok: false, error: "不允许的 meta 键名" })
      return
    }
    try {
      sendJson(res, 200, { ok: true, value: getDb().getMeta(key) })
    } catch (err) {
      sendJson(res, 500, { ok: false, error: "读取 meta 失败" })
    }
  })

  router.add("POST", "/api/games/meta", function (req, res) {
    readJsonBody(req).then(function (body) {
      const key = String(body.key || "").trim()
      if (!key) throw new HttpError(400, "缺少 key 字段")
      // 键名白名单：只允许迁移标记本身和它的「已迁条目」前缀
      if (!isAllowedMetaKey(key)) throw new HttpError(400, "不允许的 meta 键名")
      // value 允许 null（表示清掉该键），其余一律转成字符串存
      const value = body.value === undefined || body.value === null ? "" : String(body.value)
      // 长度限制：meta 只放标记，不该塞长文本
      if (value.length > META_VALUE_MAX_LENGTH) {
        throw new HttpError(400, "meta 的值太长了（上限 " + META_VALUE_MAX_LENGTH + " 字符）")
      }
      getDb().setMeta(key, value)
      sendJson(res, 200, { ok: true })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "写入 meta 失败" })
    })
  })
}

module.exports = {
  openDb: openDb,
  defaultDbPath: defaultDbPath,
  registerGamesRoutes: registerGamesRoutes,
  MIGRATION_FLAG: MIGRATION_FLAG,
  SCHEMA: SCHEMA
}
