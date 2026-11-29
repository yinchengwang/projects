# 游戏中心扩容与排行榜系统 实施计划 · 第 0 批（数据库链路）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用现有 4 个游戏（贪吃蛇、2048、数独、消消乐）打通「SQLite 数据库 → 统一计分 → 排行榜 → 历史记录」全链路，为后续 13 个新游戏铺好地基。

**Architecture:** 服务端新增 `games-db.js` 封装 `node:sqlite`（Node 24 内置，零 npm 依赖），提供建表/迁移/查询；新增 9 个 REST 接口挂进 `server/app.js`。浏览器侧新增 `shared/games/api.js`（HTTP 封装）、`shared/games/scoring.js`（统一算分）、`shared/games/engine-adapter.js`（把 4 个旧引擎包成统一契约）。现有 4 个引擎的存档读写点改为走 API。

**Tech Stack:** Node.js v24.17.0（`node:sqlite` 内置模块）、`node:http`（现有自研路由）、原生 ES2020 + DOM（浏览器侧，零构建）、`node:test` + `node:assert`（测试）

## Global Constraints

- **零 npm 依赖** —— 不新增任何 package.json 依赖，`node:sqlite` 是 Node 内置的
- **零构建步骤** —— 浏览器侧原生 ES2020，用 `web/cjs-loader.js` 加载 CommonJS 模块
- **Node 版本下限：v24.17.0** —— `node:sqlite` 需要 22.5+，实测 24.17.0 可用
- **代码风格**：`function name (args) {`（函数名与括号间有空格）、2 空格缩进、**行末无分号**
- **注释用简体中文**
- **数据库路径**：环境变量 `GAMES_DB_PATH` 覆盖，默认 `apps/web/data/games.db`（开发）/ `%LOCALAPPDATA%\WorkbenchApp\games.db`（安装后）
- **表名与列名全小写下划线**（`scores`、`progress`、`achievements`、`meta`）
- **接口前缀**：`/api/games/`
- **所有测试必须通过**：`cd apps/web && node tests/run-all.js` 退出码 0
- **数据库文件不入库**：根 `.gitignore` 第 58 行已有 `data/`，不要重复添加规则

---

## 文件结构

### 新建

| 文件 | 职责 |
|---|---|
| `apps/web/server/games-db.js` | SQLite 封装：建表、迁移、增删改查、统计聚合 |
| `apps/web/server/body.js` | JSON 请求体读取（现有服务端没有这个能力） |
| `apps/web/shared/games/api.js` | 浏览器侧 HTTP 封装：9 个接口各一个函数 |
| `apps/web/shared/games/scoring.js` | 统一算分 `computeScore` |
| `apps/web/shared/games/engine-adapter.js` | 把 4 个旧引擎包成统一契约 |
| `apps/web/web/games/pages/leaderboard.js` | 排行榜页 |
| `apps/web/web/games/pages/history.js` | 历史记录页 |
| `apps/web/tests/games-db.test.js` | 数据库层测试 |
| `apps/web/tests/games-scoring.test.js` | 计分层测试 |
| `apps/web/tests/games-api.test.js` | 接口层测试 |

### 修改

| 文件 | 改什么 |
|---|---|
| `apps/web/server/app.js` | 挂 9 个游戏接口 |
| `apps/web/server/main.js` | 启动时确保数据目录存在 |
| `apps/web/shared/games/storage.js` | 降级为「迁移期只读 + 迁移函数」 |
| `apps/web/shared/games/achievements.js` | 解锁改走 `api.js` |
| `apps/web/shared/games/snake.js` | 最高分改走 `api.js` |
| `apps/web/shared/games/game2048.js` | 最高分改走 `api.js`（与 snake 同一做法） |
| `apps/web/shared/games/sudoku.js` | 关卡进度改走 `api.js` |
| `apps/web/shared/games/match3.js` | 关卡进度改走 `api.js` |
| `apps/web/web/games/browser.js` | 登记排行榜页、历史页 |
| `apps/web/web/games/router.js` | 加两条路由 |
| `apps/web/web/games/pages/index.js` | 汇总数据改走 `api.getOverview()` |
| `apps/web/web/games/style.css` | 新页面样式 |
| `apps/web/web/games/pages/snake.js` | 结算时写库 |
| `apps/web/web/games/pages/game2048.js` | 结算时写库（与 snake 同一做法） |
| `apps/web/web/games/pages/sudoku.js` | 结算时写库（与 snake 同一做法） |
| `apps/web/web/games/pages/match3.js` | 结算时写库（与 snake 同一做法） |

---

## Task 1: 统一计分函数

**Files:**
- Create: `apps/web/shared/games/scoring.js`
- Test: `apps/web/tests/games-scoring.test.js`

**Interfaces:**
- Consumes: 无（纯函数，第一个任务）
- Produces:
  - `computeScore(opts) → number`
    - `opts.base: number` — 基础分
    - `opts.level: number` — 难度系数，默认 1
    - `opts.durationMs: number` — 实际用时（毫秒），默认 0
    - `opts.timeCap: number` — 用时封顶（毫秒），默认 0 表示不限
    - `opts.hints: number` — 提示/重试次数，默认 0
    - `opts.penaltyPerHint: number` — 每提示扣多少分，默认 0
  - `clampScore(n) → number` — 夹到 0 以上并取整

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-scoring.test.js`：

```js
"use strict"
/**
 * games-scoring.test.js —— 统一计分函数
 */

const test = require("node:test")
const assert = require("node:assert")

const { computeScore, clampScore } = require("../shared/games/scoring.js")

test("基础分乘难度系数", function () {
  assert.strictEqual(computeScore({ base: 100, level: 2 }), 200)
  assert.strictEqual(computeScore({ base: 100 }), 100)
})

test("用时超过封顶的部分每秒扣 1 分", function () {
  // 封顶 10 秒，实际用了 15 秒 → 超 5 秒 → 扣 5 分
  assert.strictEqual(
    computeScore({ base: 100, durationMs: 15000, timeCap: 10000 }),
    95
  )
})

test("用时没超封顶不扣分", function () {
  assert.strictEqual(
    computeScore({ base: 100, durationMs: 5000, timeCap: 10000 }),
    100
  )
})

test("没有 timeCap 就不按用时扣分", function () {
  assert.strictEqual(computeScore({ base: 100, durationMs: 999999 }), 100)
})

test("提示次数按 penaltyPerHint 扣分", function () {
  // base 300 - 3×50 = 150
  assert.strictEqual(
    computeScore({ base: 300, hints: 3, penaltyPerHint: 50 }),
    150
  )
})

test("提示扣分超过基础分时夹到 0", function () {
  // base 100 - 3×50 = -50 → 夹到 0
  assert.strictEqual(
    computeScore({ base: 100, hints: 3, penaltyPerHint: 50 }),
    0
  )
})

test("最终分最低 0，不会是负数", function () {
  assert.strictEqual(computeScore({ base: 10, hints: 10, penaltyPerHint: 50 }), 0)
})

test("小数基础分会取整", function () {
  assert.strictEqual(computeScore({ base: 100.7 }), 101)
})

test("clampScore 把负数夹到 0", function () {
  assert.strictEqual(clampScore(-5), 0)
  assert.strictEqual(clampScore(5.6), 6)
  assert.strictEqual(clampScore(0), 0)
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-scoring.test.js`
Expected: FAIL，报 `Cannot find module '../shared/games/scoring.js'`

- [ ] **Step 3: 写实现**

创建 `apps/web/shared/games/scoring.js`：

```js
"use strict"
/**
 * scoring.js —— 统一计分
 *
 * 所有游戏的分数都走这里，排行榜才有可比性。
 *
 * 公式：
 *   最终分 = 基础分 × 难度系数 − 用时惩罚 − 提示惩罚（最低 0）
 *
 * 用时惩罚：超出 timeCap 的部分，每秒扣 1 分
 * 提示惩罚：提示次数 × penaltyPerHint
 */

/**
 * 把分数夹到 0 以上并取整。
 * @param {number} n
 * @returns {number}
 */
function clampScore (n) {
  const v = Number(n)
  if (!isFinite(v)) return 0
  return Math.max(0, Math.round(v))
}

/**
 * 算最终得分。
 * @param {object} opts
 * @param {number} opts.base 基础分
 * @param {number} [opts.level] 难度系数，默认 1
 * @param {number} [opts.durationMs] 实际用时（毫秒），默认 0
 * @param {number} [opts.timeCap] 用时封顶（毫秒），0 表示不限
 * @param {number} [opts.hints] 提示/重试次数，默认 0
 * @param {number} [opts.penaltyPerHint] 每提示扣多少分，默认 0
 * @returns {number}
 */
function computeScore (opts) {
  const o = opts || {}
  const base = Number(o.base) || 0
  const level = o.level === undefined || o.level === null ? 1 : (Number(o.level) || 0)
  const durationMs = Number(o.durationMs) || 0
  const timeCap = Number(o.timeCap) || 0
  const hints = Number(o.hints) || 0
  const penaltyPerHint = Number(o.penaltyPerHint) || 0

  let score = base * level

  if (timeCap > 0 && durationMs > timeCap) {
    // 超出的部分按秒算，每秒扣 1 分
    score -= Math.floor((durationMs - timeCap) / 1000)
  }
  if (hints > 0 && penaltyPerHint > 0) {
    score -= hints * penaltyPerHint
  }
  return clampScore(score)
}

module.exports = { computeScore: computeScore, clampScore: clampScore }
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd apps/web && node tests/games-scoring.test.js`
Expected: PASS，8 个用例全过

- [ ] **Step 5: 提交**

```bash
git add apps/web/shared/games/scoring.js apps/web/tests/games-scoring.test.js
git commit -m "feat(games): 统一计分函数 computeScore"
```

---

## Task 2: SQLite 数据库层

**Files:**
- Create: `apps/web/server/games-db.js`
- Test: `apps/web/tests/games-db.test.js`

**Interfaces:**
- Consumes: 无
- Produces:
  - `openDb(dbPath) → object` — 打开（不存在则建）数据库，返回带以下方法的句柄：
    - `insertScore(rec) → {id, score, rank, isBest}`
      - `rec: {game, score, level, durationMs, steps, hints, detail}`
    - `getScores(game, limit) → Array<object>` — 按分数倒序
    - `getStats(game) → {game, best, plays, avg, rank}`
    - `getHistory(opts) → Array<object>` — 按时间倒序
      - `opts: {game, from, to, limit}`
    - `getProgress(game) → object` — key → value
    - `setProgress(game, key, value) → boolean`
    - `getAchievements() → Array<{id, unlockedAt}>`
    - `unlockAchievement(id) → boolean`
    - `getMeta(key) → string|null`
    - `setMeta(key, value) → boolean`
    - `getOverview() → object`
    - `close() → void`
  - `defaultDbPath() → string` — 按环境变量算出的默认路径
  - `MIGRATION_FLAG` — 常量 `"migrated_from_localstorage"`

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-db.test.js`：

```js
"use strict"
/**
 * games-db.test.js —— 游戏数据库层
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")

const { openDb, defaultDbPath, MIGRATION_FLAG } = require("../server/games-db.js")

/** 每个用例一个临时库 */
function tempDb () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gamedb-"))
  const db = openDb(path.join(dir, "test.db"))
  return { db: db, dir: dir }
}

test("数据库文件会被创建", function () {
  const t = tempDb()
  try {
    assert.ok(fs.existsSync(path.join(t.dir, "test.db")))
  } finally { t.db.close() }
})

test("写入一局成绩后能读回来", function () {
  const t = tempDb()
  try {
    const r = t.db.insertScore({ game: "snake", score: 120, durationMs: 30000 })
    assert.ok(r.id > 0)
    const list = t.db.getScores("snake", 20)
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].score, 120)
    assert.strictEqual(list[0].game, "snake")
  } finally { t.db.close() }
})

test("排行榜按分数倒序", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "tetris", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 300, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 200, durationMs: 1000 })
    const list = t.db.getScores("tetris", 20)
    assert.deepStrictEqual(list.map(function (x) { return x.score }), [300, 200, 100])
  } finally { t.db.close() }
})

test("不同游戏的榜互不干扰", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 10, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 99, durationMs: 1000 })
    assert.strictEqual(t.db.getScores("snake", 20).length, 1)
    assert.strictEqual(t.db.getScores("tetris", 20).length, 1)
  } finally { t.db.close() }
})

test("insertScore 返回名次与是否破纪录", function () {
  const t = tempDb()
  try {
    const a = t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    assert.strictEqual(a.rank, 1)
    assert.strictEqual(a.isBest, true)
    const b = t.db.insertScore({ game: "snake", score: 50, durationMs: 1000 })
    assert.strictEqual(b.rank, 2)
    assert.strictEqual(b.isBest, false)
    const c = t.db.insertScore({ game: "snake", score: 150, durationMs: 1000 })
    assert.strictEqual(c.rank, 1)
    assert.strictEqual(c.isBest, true)
  } finally { t.db.close() }
})

test("统计：最高分、局数、平均分、名次", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "snake", score: 300, durationMs: 1000 })
    const s = t.db.getStats("snake")
    assert.strictEqual(s.best, 300)
    assert.strictEqual(s.plays, 2)
    assert.strictEqual(s.avg, 200)
    assert.strictEqual(s.rank, 1)
  } finally { t.db.close() }
})

test("历史记录按时间倒序，支持游戏与日期过滤", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 1, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 2, durationMs: 1000 })
    const all = t.db.getHistory({ limit: 50 })
    assert.strictEqual(all.length, 2)
    assert.ok(all[0].playedAt >= all[1].playedAt, "应按时间倒序")
    assert.strictEqual(t.db.getHistory({ game: "tetris", limit: 50 }).length, 1)
  } finally { t.db.close() }
})

test("关卡进度能存能读", function () {
  const t = tempDb()
  try {
    t.db.setProgress("sudoku", "chapter:1", { unlocked: true, stars: 3 })
    const p = t.db.getProgress("sudoku")
    assert.deepStrictEqual(p["chapter:1"], { unlocked: true, stars: 3 })
  } finally { t.db.close() }
})

test("成就能解锁且不重复解锁", function () {
  const t = tempDb()
  try {
    assert.strictEqual(t.db.unlockAchievement("snake_score_100"), true)
    assert.strictEqual(t.db.unlockAchievement("snake_score_100"), false)
    const list = t.db.getAchievements()
    assert.strictEqual(list.length, 1)
    assert.strictEqual(list[0].id, "snake_score_100")
  } finally { t.db.close() }
})

test("meta 能存能读", function () {
  const t = tempDb()
  try {
    assert.strictEqual(t.db.getMeta(MIGRATION_FLAG), null)
    t.db.setMeta(MIGRATION_FLAG, "v1")
    assert.strictEqual(t.db.getMeta(MIGRATION_FLAG), "v1")
  } finally { t.db.close() }
})

test("overview 汇总各游戏统计", function () {
  const t = tempDb()
  try {
    t.db.insertScore({ game: "snake", score: 100, durationMs: 1000 })
    t.db.insertScore({ game: "tetris", score: 200, durationMs: 1000 })
    const o = t.db.getOverview()
    assert.strictEqual(o.snake.best, 100)
    assert.strictEqual(o.snake.plays, 1)
    assert.strictEqual(o.tetris.best, 200)
  } finally { t.db.close() }
})

test("defaultDbPath 认 GAMES_DB_PATH 环境变量", function () {
  const old = process.env.GAMES_DB_PATH
  process.env.GAMES_DB_PATH = "X:/custom/games.db"
  try {
    assert.strictEqual(defaultDbPath(), "X:/custom/games.db")
  } finally {
    if (old === undefined) delete process.env.GAMES_DB_PATH
    else process.env.GAMES_DB_PATH = old
  }
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-db.test.js`
Expected: FAIL，报 `Cannot find module '../server/games-db.js'`

- [ ] **Step 3: 写实现**

创建 `apps/web/server/games-db.js`：

```js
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

/** 迁移标记：老 localStorage 数据是否已导入过 */
const MIGRATION_FLAG = "migrated_from_localstorage"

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
    return {
      id: row.id,
      game: row.game,
      score: row.score,
      level: row.level,
      durationMs: row.duration_ms,
      steps: row.steps,
      hints: row.hints,
      detail: row.detail ? JSON.parse(row.detail) : null,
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
      if (o.from) { where.push("played_at >= ?"); params.push(Number(o.from)) }
      if (o.to) { where.push("played_at <= ?"); params.push(Number(o.to)) }
      const sql = "SELECT * FROM scores" +
        (where.length ? " WHERE " + where.join(" AND ") : "") +
        " ORDER BY played_at DESC LIMIT ?"
      params.push(lim)
      const rows = db.prepare(sql).all.apply(db.prepare(sql), params)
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

module.exports = {
  openDb: openDb,
  defaultDbPath: defaultDbPath,
  MIGRATION_FLAG: MIGRATION_FLAG,
  SCHEMA: SCHEMA
}
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd apps/web && node tests/games-db.test.js`
Expected: PASS，12 个用例全过

- [ ] **Step 5: 提交**

```bash
git add apps/web/server/games-db.js apps/web/tests/games-db.test.js
git commit -m "feat(games): SQLite 数据库层 —— 建表/成绩/统计/进度/成就"
```

---

## Task 3: 请求体读取与 9 个游戏接口

**Files:**
- Create: `apps/web/server/body.js`
- Create: `apps/web/tests/games-api.test.js`
- Modify: `apps/web/server/app.js`

**Interfaces:**
- Consumes: `openDb(dbPath)` from `server/games-db.js`（Task 2）
- Produces:
  - `readJsonBody(req, limitBytes) → Promise<object>` from `server/body.js`
  - `registerGamesRoutes(router, sendJson, db) → void` from `server/games-db.js`
    - `db` 为 `openDb()` 返回的句柄
  - 9 个接口（见下表）

| 方法 | 路径 | 入参 | 返回 |
|---|---|---|---|
| GET | `/api/games/scores` | `?game=&limit=` | `{ok:true, scores:[...]}` |
| GET | `/api/games/scores/stats` | `?game=` | `{ok:true, stats:{...}}` |
| GET | `/api/games/history` | `?game=&from=&to=&limit=` | `{ok:true, history:[...]}` |
| POST | `/api/games/scores` | body `{game,score,level,durationMs,steps,hints,detail}` | `{ok:true, id, rank, isBest, score}` |
| GET | `/api/games/progress` | `?game=` | `{ok:true, progress:{...}}` |
| POST | `/api/games/progress` | body `{game, key, value}` | `{ok:true}` |
| GET | `/api/games/achievements` | 无 | `{ok:true, achievements:[...]}` |
| POST | `/api/games/achievements` | body `{id}` | `{ok:true, unlocked:boolean}` |
| GET | `/api/games/overview` | 无 | `{ok:true, overview:{...}}` |

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-api.test.js`：

```js
"use strict"
/**
 * games-api.test.js —— 游戏接口（起真服务打 HTTP）
 */

const test = require("node:test")
const assert = require("node:assert")
const fs = require("node:fs")
const os = require("node:os")
const path = require("node:path")

const { createApp } = require("../server/app.js")
const { openDb } = require("../server/games-db.js")

/** 起一个带游戏接口的临时服务 */
function startServer () {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "gameapi-"))
  const db = openDb(path.join(dir, "test.db"))
  const app = createApp({ gamesDb: db })
  return app.listen(0).then(function (port) {
    return { base: "http://127.0.0.1:" + port, db: db, dir: dir }
  })
}

/** 发一个 JSON 请求 */
function req (base, method, route, body) {
  const opts = { method: method, headers: {} }
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json"
    opts.body = JSON.stringify(body)
  }
  return fetch(base + route, opts).then(function (r) {
    return r.json().then(function (j) { return { status: r.status, body: j } })
  })
}

/**
 * 关掉临时服务。
 *
 * fetch 走的是 keep-alive 连接，server.close() 会等连接结束才回调，
 * 所以先 closeAllConnections() 断开残留连接，测试进程才能退出 ——
 * 否则 run-all.js 会挂死。
 *
 * @param {object} s startServer 返回的句柄
 * @returns {Promise}
 */
function stopServer (s) {
  s.app.server.closeAllConnections()
  return s.app.close().then(function () { s.db.close() })
}

test("写入一局成绩后能读排行榜", async function () {
  const s = await startServer()
  try {
    const w = await req(s.base, "POST", "/api/games/scores", {
      game: "snake", score: 250, durationMs: 30000
    })
    assert.strictEqual(w.status, 200)
    assert.strictEqual(w.body.ok, true)
    assert.strictEqual(w.body.isBest, true)
    assert.strictEqual(w.body.rank, 1)

    const r = await req(s.base, "GET", "/api/games/scores?game=snake")
    assert.strictEqual(r.body.scores.length, 1)
    assert.strictEqual(r.body.scores[0].score, 250)
  } finally { await stopServer(s) }
})

test("统计接口返回最高分与局数", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 100, durationMs: 1000 })
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 300, durationMs: 1000 })
    const r = await req(s.base, "GET", "/api/games/scores/stats?game=snake")
    assert.strictEqual(r.body.stats.best, 300)
    assert.strictEqual(r.body.stats.plays, 2)
    assert.strictEqual(r.body.stats.avg, 200)
  } finally { await stopServer(s) }
})

test("历史接口按时间倒序", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 1, durationMs: 1000 })
    await req(s.base, "POST", "/api/games/scores", { game: "tetris", score: 2, durationMs: 1000 })
    const r = await req(s.base, "GET", "/api/games/history")
    assert.strictEqual(r.body.history.length, 2)
    assert.ok(r.body.history[0].playedAt >= r.body.history[1].playedAt)
  } finally { await stopServer(s) }
})

test("进度能写能读", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/progress", {
      game: "sudoku", key: "chapter:1", value: { unlocked: true, stars: 2 }
    })
    const r = await req(s.base, "GET", "/api/games/progress?game=sudoku")
    assert.deepStrictEqual(r.body.progress["chapter:1"], { unlocked: true, stars: 2 })
  } finally { await stopServer(s) }
})

test("成就能解锁，重复解锁返回 unlocked:false", async function () {
  const s = await startServer()
  try {
    const a = await req(s.base, "POST", "/api/games/achievements", { id: "snake_score_100" })
    assert.strictEqual(a.body.unlocked, true)
    const b = await req(s.base, "POST", "/api/games/achievements", { id: "snake_score_100" })
    assert.strictEqual(b.body.unlocked, false)
  } finally { await stopServer(s) }
})

test("overview 返回各游戏汇总", async function () {
  const s = await startServer()
  try {
    await req(s.base, "POST", "/api/games/scores", { game: "snake", score: 100, durationMs: 1000 })
    const r = await req(s.base, "GET", "/api/games/overview")
    assert.strictEqual(r.body.overview.snake.best, 100)
  } finally { await stopServer(s) }
})

test("非法 JSON 返回 400", async function () {
  const s = await startServer()
  try {
    const r = await fetch(s.base + "/api/games/scores", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{ 这不是 JSON"
    })
    assert.strictEqual(r.status, 400)
  } finally { await stopServer(s) }
})

test("缺 game 字段返回 400", async function () {
  const s = await startServer()
  try {
    const r = await req(s.base, "POST", "/api/games/scores", { score: 100 })
    assert.strictEqual(r.status, 400)
  } finally { await stopServer(s) }
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-api.test.js`
Expected: FAIL，报 `Cannot find module '../server/body.js'` 或路由 404

- [ ] **Step 3: 写请求体读取工具**

创建 `apps/web/server/body.js`：

```js
"use strict"
/**
 * body.js —— 请求体读取
 *
 * 现有服务端全是只读 GET，没有读请求体的能力。
 * 写接口要用 JSON 请求体，所以补这一个工具。
 */

const { HttpError } = require("./router.js")

/** 默认上限 64KB —— 成绩记录很小，够用 */
const DEFAULT_LIMIT = 64 * 1024

/**
 * 读 JSON 请求体。
 *
 * 空 body 返回 {}（不算错）。
 * 非法 JSON 或超上限抛 HttpError(400)。
 *
 * @param {object} req Node 的 IncomingMessage
 * @param {number} [limitBytes] 上限，默认 64KB
 * @returns {Promise<object>}
 */
function readJsonBody (req, limitBytes) {
  const limit = Number(limitBytes) || DEFAULT_LIMIT
  return new Promise(function (resolve, reject) {
    const chunks = []
    let size = 0
    let settled = false

    const fail = function (msg) {
      if (settled) return
      settled = true
      reject(new HttpError(400, msg))
    }

    req.on("data", function (chunk) {
      size += chunk.length
      if (size > limit) {
        fail("请求体过大（上限 " + limit + " 字节）")
        req.destroy()
        return
      }
      chunks.push(chunk)
    })
    req.on("error", function () { fail("请求体读取失败") })
    req.on("end", function () {
      if (settled) return
      const text = Buffer.concat(chunks).toString("utf8").trim()
      if (text === "") { settled = true; resolve({}); return }
      try {
        const parsed = JSON.parse(text)
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          fail("请求体必须是 JSON 对象")
          return
        }
        settled = true
        resolve(parsed)
      } catch (e) {
        fail("请求体不是合法 JSON")
      }
    })
  })
}

module.exports = { readJsonBody: readJsonBody, DEFAULT_LIMIT: DEFAULT_LIMIT }
```

- [ ] **Step 4: 在 games-db.js 里加路由注册**

在 `apps/web/server/games-db.js` 末尾，`module.exports` 之前插入：

```js
/** 注册 9 个游戏接口 */
function registerGamesRoutes (router, sendJson, db) {
  const { readJsonBody } = require("./body.js")

  function needGame (body) {
    const game = String(body.game || "").trim()
    if (!game) throw new HttpError(400, "缺少 game 字段")
    return game
  }

  router.add("GET", "/api/games/scores", function (req, res, params, query) {
    const game = String(query.get("game") || "")
    if (!game) { sendJson(res, 400, { ok: false, error: "缺少 game 参数" }); return }
    const limit = Number(query.get("limit") || 20)
    sendJson(res, 200, { ok: true, scores: db.getScores(game, limit) })
  })

  router.add("GET", "/api/games/scores/stats", function (req, res, params, query) {
    const game = String(query.get("game") || "")
    if (!game) { sendJson(res, 400, { ok: false, error: "缺少 game 参数" }); return }
    sendJson(res, 200, { ok: true, stats: db.getStats(game) })
  })

  router.add("GET", "/api/games/history", function (req, res, params, query) {
    const opts = {
      game: query.get("game") || undefined,
      from: query.get("from") ? Number(query.get("from")) : undefined,
      to: query.get("to") ? Number(query.get("to")) : undefined,
      limit: query.get("limit") ? Number(query.get("limit")) : undefined
    }
    sendJson(res, 200, { ok: true, history: db.getHistory(opts) })
  })

  router.add("POST", "/api/games/scores", function (req, res) {
    readJsonBody(req).then(function (body) {
      const game = needGame(body)
      const rec = {
        game: game,
        score: body.score,
        level: body.level,
        durationMs: body.durationMs,
        steps: body.steps,
        hints: body.hints,
        detail: body.detail
      }
      const r = db.insertScore(rec)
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
    sendJson(res, 200, { ok: true, progress: db.getProgress(game) })
  })

  router.add("POST", "/api/games/progress", function (req, res) {
    readJsonBody(req).then(function (body) {
      const game = needGame(body)
      const key = String(body.key || "").trim()
      if (!key) throw new HttpError(400, "缺少 key 字段")
      db.setProgress(game, key, body.value === undefined ? null : body.value)
      sendJson(res, 200, { ok: true })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "写入进度失败" })
    })
  })

  router.add("GET", "/api/games/achievements", function (req, res) {
    sendJson(res, 200, { ok: true, achievements: db.getAchievements() })
  })

  router.add("POST", "/api/games/achievements", function (req, res) {
    readJsonBody(req).then(function (body) {
      const id = String(body.id || "").trim()
      if (!id) throw new HttpError(400, "缺少 id 字段")
      sendJson(res, 200, { ok: true, unlocked: db.unlockAchievement(id) })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "解锁成就失败" })
    })
  })

  router.add("GET", "/api/games/overview", function (req, res) {
    sendJson(res, 200, { ok: true, overview: db.getOverview() })
  })
}
```

同时在 `games-db.js` 顶部加 `HttpError` 的 require：

```js
const { HttpError } = require("./router.js")
```

并把 `module.exports` 改成：

```js
module.exports = {
  openDb: openDb,
  defaultDbPath: defaultDbPath,
  registerGamesRoutes: registerGamesRoutes,
  MIGRATION_FLAG: MIGRATION_FLAG,
  SCHEMA: SCHEMA
}
```

- [ ] **Step 5: 在 app.js 里挂上接口**

在 `apps/web/server/app.js` 的 `require` 区加：

```js
const { openDb, registerGamesRoutes } = require("./games-db.js")
```

在 `createApp` 里，`const options = opts || {}` 之后加：

```js
  // 游戏数据库：外部传入优先（测试用临时库），否则按默认路径开
  const gamesDb = options.gamesDb || openDb()
```

在 `registerAiTimerRoutes(router, sendJson)` 之后加：

```js
  registerGamesRoutes(router, sendJson, gamesDb)
```

在 `createApp` 的返回对象里加 `gamesDb: gamesDb`。

- [ ] **Step 6: 跑测试确认通过**

Run: `cd apps/web && node tests/games-api.test.js`
Expected: PASS，8 个用例全过

- [ ] **Step 7: 跑全量测试确认没弄坏别的**

Run: `cd apps/web && node tests/run-all.js`
Expected: 全部通过，退出码 0

- [ ] **Step 8: 提交**

```bash
git add apps/web/server/body.js apps/web/server/games-db.js apps/web/server/app.js apps/web/tests/games-api.test.js
git commit -m "feat(games): 9 个游戏接口 + JSON 请求体读取"
```

---

## Task 4: 浏览器侧 API 封装

**Files:**
- Create: `apps/web/shared/games/api.js`
- Test: `apps/web/tests/games-api-client.test.js`

**Interfaces:**
- Consumes: Task 3 的 9 个接口
- Produces: `api` 对象，各函数返回 Promise：
  - `api.getScores(game, limit) → Promise<Array<object>>`
  - `api.getStats(game) → Promise<object>`
  - `api.getHistory(opts) → Promise<Array<object>>`
  - `api.saveScore(rec) → Promise<{id, rank, isBest, score}>`
  - `api.getProgress(game) → Promise<object>`
  - `api.saveProgress(game, key, value) → Promise<boolean>`
  - `api.getAchievements() → Promise<Array<object>>`
  - `api.unlockAchievement(id) → Promise<boolean>`
  - `api.getOverview() → Promise<object>`

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-api-client.test.js`：

```js
"use strict"
/**
 * games-api-client.test.js —— 浏览器侧 API 封装
 *
 * 用一个假 fetch 验证：URL 拼法、参数传递、返回值拆包。
 */

const test = require("node:test")
const assert = require("node:assert")

/** 记录调用并返回预设结果 */
function fakeFetch (payload) {
  const calls = []
  global.fetch = function (url, opts) {
    calls.push({ url: url, opts: opts })
    return Promise.resolve({
      json: function () { return Promise.resolve(payload) }
    })
  }
  return calls
}

test("getScores 拼对 URL", async function () {
  const calls = fakeFetch({ ok: true, scores: [] })
  const api = require("../shared/games/api.js")
  await api.getScores("tetris", 10)
  assert.strictEqual(calls[0].url, "/api/games/scores?game=tetris&limit=10")
})

test("getScores 拆出 scores 数组", async function () {
  fakeFetch({ ok: true, scores: [{ id: 1, score: 100 }] })
  const api = require("../shared/games/api.js")
  const list = await api.getScores("tetris")
  assert.strictEqual(list.length, 1)
  assert.strictEqual(list[0].score, 100)
})

test("saveScore 发 POST 且带 JSON 体", async function () {
  const calls = fakeFetch({ ok: true, id: 7, rank: 1, isBest: true, score: 300 })
  const api = require("../shared/games/api.js")
  const r = await api.saveScore({ game: "tetris", score: 300, durationMs: 1000 })
  assert.strictEqual(calls[0].opts.method, "POST")
  assert.strictEqual(calls[0].opts.headers["Content-Type"], "application/json")
  assert.deepStrictEqual(JSON.parse(calls[0].opts.body), {
    game: "tetris", score: 300, durationMs: 1000
  })
  assert.strictEqual(r.isBest, true)
  assert.strictEqual(r.rank, 1)
})

test("getOverview 拆出 overview", async function () {
  fakeFetch({ ok: true, overview: { snake: { best: 10 } } })
  const api = require("../shared/games/api.js")
  const o = await api.getOverview()
  assert.strictEqual(o.snake.best, 10)
})

test("saveProgress 用 POST", async function () {
  const calls = fakeFetch({ ok: true })
  const api = require("../shared/games/api.js")
  await api.saveProgress("sudoku", "chapter:1", { stars: 3 })
  assert.strictEqual(calls[0].opts.method, "POST")
  assert.strictEqual(calls[0].url, "/api/games/progress")
})

test("接口报错时 Promise reject", async function () {
  global.fetch = function () {
    return Promise.resolve({
      json: function () { return Promise.resolve({ ok: false, error: "缺少 game 参数" }) }
    })
  }
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getScores("") })
})

test("网络异常时 Promise reject", async function () {
  global.fetch = function () { return Promise.reject(new Error("网络断了")) }
  const api = require("../shared/games/api.js")
  await assert.rejects(function () { return api.getOverview() })
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-api-client.test.js`
Expected: FAIL，报 `Cannot find module '../shared/games/api.js'`

- [ ] **Step 3: 写实现**

创建 `apps/web/shared/games/api.js`：

```js
"use strict"
/**
 * api.js —— 游戏接口的浏览器侧封装
 *
 * 页面只认这一层，不直接写 fetch。
 * 所有函数在接口返回 ok:false 时 reject，错误信息在 err.message 里。
 */

/**
 * 发一个请求。
 * @param {string} url
 * @param {object} [opts] fetch 的第二参数
 * @returns {Promise<object>} 解析后的 JSON
 */
function request (url, opts) {
  return fetch(url, opts || {}).then(function (res) {
    return res.json().then(function (data) {
      if (!data || data.ok === false) {
        throw new Error((data && data.error) || "接口返回失败")
      }
      return data
    })
  })
}

/**
 * 发一个 JSON POST。
 * @param {string} url
 * @param {object} body
 * @returns {Promise<object>}
 */
function post (url, body) {
  return request(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body)
  })
}

/** 游戏接口集合 */
const api = {
  /**
   * 读排行榜。
   * @param {string} game
   * @param {number} [limit]
   * @returns {Promise<Array<object>>}
   */
  getScores: function (game, limit) {
    return request("/api/games/scores?game=" + encodeURIComponent(game) +
      "&limit=" + Number(limit || 20)).then(function (d) { return d.scores || [] })
  },

  /**
   * 读个人统计。
   * @param {string} game
   * @returns {Promise<object>}
   */
  getStats: function (game) {
    return request("/api/games/scores/stats?game=" + encodeURIComponent(game))
      .then(function (d) { return d.stats || {} })
  },

  /**
   * 读历史记录。
   * @param {{game?:string, from?:number, to?:number, limit?:number}} opts
   * @returns {Promise<Array<object>>}
   */
  getHistory: function (opts) {
    const o = opts || {}
    let q = ""
    if (o.game) q += "game=" + encodeURIComponent(o.game)
    if (o.from) q += (q ? "&" : "") + "from=" + Number(o.from)
    if (o.to) q += (q ? "&" : "") + "to=" + Number(o.to)
    if (o.limit) q += (q ? "&" : "") + "limit=" + Number(o.limit)
    return request("/api/games/history" + (q ? "?" + q : ""))
      .then(function (d) { return d.history || [] })
  },

  /**
   * 写一局成绩。
   * @param {object} rec
   * @returns {Promise<{id:number, rank:number, isBest:boolean, score:number}>}
   */
  saveScore: function (rec) {
    return post("/api/games/scores", rec).then(function (d) {
      return { id: d.id, rank: d.rank, isBest: d.isBest, score: d.score }
    })
  },

  /**
   * 读关卡进度。
   * @param {string} game
   * @returns {Promise<object>}
   */
  getProgress: function (game) {
    return request("/api/games/progress?game=" + encodeURIComponent(game))
      .then(function (d) { return d.progress || {} })
  },

  /**
   * 写关卡进度。
   * @param {string} game
   * @param {string} key
   * @param {*} value
   * @returns {Promise<boolean>}
   */
  saveProgress: function (game, key, value) {
    return post("/api/games/progress", { game: game, key: key, value: value })
      .then(function () { return true })
  },

  /**
   * 读已解锁成就。
   * @returns {Promise<Array<object>>}
   */
  getAchievements: function () {
    return request("/api/games/achievements")
      .then(function (d) { return d.achievements || [] })
  },

  /**
   * 解锁成就。
   * @param {string} id
   * @returns {Promise<boolean>} 本次是否新解锁
   */
  unlockAchievement: function (id) {
    return post("/api/games/achievements", { id: id })
      .then(function (d) { return !!d.unlocked })
  },

  /**
   * 读各游戏汇总。
   * @returns {Promise<object>}
   */
  getOverview: function () {
    return request("/api/games/overview").then(function (d) { return d.overview || {} })
  }
}

module.exports = api
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd apps/web && node tests/games-api-client.test.js`
Expected: PASS，7 个用例全过

- [ ] **Step 5: 提交**

```bash
git add apps/web/shared/games/api.js apps/web/tests/games-api-client.test.js
git commit -m "feat(games): 浏览器侧 API 封装 api.js"
```

---

## Task 5: localStorage 老数据迁移

**Files:**
- Create: `apps/web/shared/games/migrate.js`
- Test: `apps/web/tests/games-migrate.test.js`

**Interfaces:**
- Consumes: `api` from `shared/games/api.js`（Task 4）、`MIGRATION_FLAG` from `server/games-db.js`（Task 2）
- Produces:
  - `migrateFromLocalStorage(api) → Promise<{migrated:boolean, scores:number, progress:number, achievements:number}>`
  - `readLegacyData(storage) → object` — 从一个 storage 读出老数据（便于测试）

**老存储键与结构**（已核对 `shared/games/storage.js`）：

| 键 | 结构 |
|---|---|
| `games_snake` | `{bestScore: 320}` |
| `games_game2048` | `{bestScore: ...}` |
| `games_sudoku` | `{bestScore, chapters:[{id, unlocked, stars}]}` |
| `games_match3` | `{chapters:{...}}` |
| `games_achievements` | `{unlocked:[{id, unlockedAt}], progress:{}}` |

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-migrate.test.js`：

```js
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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-migrate.test.js`
Expected: FAIL，报 `Cannot find module '../shared/games/migrate.js'`

- [ ] **Step 3: 写实现**

创建 `apps/web/shared/games/migrate.js`：

```js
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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd apps/web && node tests/games-migrate.test.js`
Expected: PASS，7 个用例全过

- [ ] **Step 5: 提交**

```bash
git add apps/web/shared/games/migrate.js apps/web/tests/games-migrate.test.js
git commit -m "feat(games): 老 localStorage 数据迁移到数据库"
```

---

## Task 6: 引擎适配层

**Files:**
- Create: `apps/web/shared/games/engine-adapter.js`
- Test: `apps/web/tests/games-engine-adapter.test.js`

**Interfaces:**
- Consumes: `snake.js`、`game2048.js`、`sudoku.js`、`match3.js`（现有 4 个引擎）
- Produces:
  - `ADAPTERS` — `game → {init, move, tick, score, isOver, isWin}`
    - `init(opts) → {state}`
    - `move(state, action) → {state, events}` — `action` 的形状各游戏不同
    - `tick(state, dt) → {state, events}`
    - `score(state) → number`
    - `isOver(state) → boolean`
    - `isWin(state) → boolean`
  - `getAdapter(game) → object` — 取不到抛错

**为什么要这层**：现有 4 个引擎各有各的导出，没有统一契约。
新写的 13 个引擎按统一契约写；旧的走适配器包一层，
这样页面层与计分层不用关心新旧。

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-engine-adapter.test.js`：

```js
"use strict"
/**
 * games-engine-adapter.test.js —— 旧引擎适配层
 */

const test = require("node:test")
const assert = require("node:assert")

const { getAdapter, ADAPTERS } = require("../shared/games/engine-adapter.js")

test("四个旧游戏都有适配器", function () {
  assert.deepStrictEqual(Object.keys(ADAPTERS).sort(), ["game2048", "match3", "snake", "sudoku"])
})

test("取不到适配器时抛错", function () {
  assert.throws(function () { getAdapter("不存在的游戏") })
})

test("贪吃蛇：开局有初始状态与分数", function () {
  const a = getAdapter("snake")
  const r = a.init({})
  assert.ok(r.state, "应有 state")
  assert.strictEqual(typeof a.score(r.state), "number")
  assert.strictEqual(a.isOver(r.state), false)
})

test("贪吃蛇：tick 之后状态会变", function () {
  const a = getAdapter("snake")
  const r = a.init({})
  const t = a.tick(r.state, 200)
  assert.ok(t.state, "tick 应返回 state")
  assert.ok(Array.isArray(t.events))
})

test("贪吃蛇：setDirection 是 move 的动作", function () {
  const a = getAdapter("snake")
  const r = a.init({})
  const m = a.move(r.state, { type: "setDirection", dir: 1 })
  assert.ok(m.state)
})

test("2048：开局 16 格，分数为 0", function () {
  const a = getAdapter("game2048")
  const r = a.init({})
  assert.strictEqual(a.score(r.state), 0)
  assert.strictEqual(a.isOver(r.state), false)
})

test("2048：move 之后分数会变或格子会动", function () {
  const a = getAdapter("game2048")
  const r = a.init({})
  const m = a.move(r.state, { type: "move", dir: "left" })
  assert.ok(m.state)
  assert.ok(Array.isArray(m.events))
})

test("数独：开局有格子", function () {
  const a = getAdapter("sudoku")
  const r = a.init({})
  assert.ok(r.state)
  assert.strictEqual(typeof a.isWin(r.state), "boolean")
})

test("数独：placeNumber 是 move 的动作", function () {
  const a = getAdapter("sudoku")
  const r = a.init({})
  const m = a.move(r.state, { type: "placeNumber", num: 1 })
  assert.ok(m.state)
})

test("消消乐：开局有棋盘", function () {
  const a = getAdapter("match3")
  const r = a.init({ level: 1 })
  assert.ok(r.state)
  assert.ok(r.state.board, "应有 board")
  assert.strictEqual(typeof a.isWin(r.state), "boolean")
})

test("所有适配器的函数签名一致", function () {
  Object.keys(ADAPTERS).forEach(function (k) {
    const a = ADAPTERS[k]
    ;["init", "move", "tick", "score", "isOver", "isWin"].forEach(function (fn) {
      assert.strictEqual(typeof a[fn], "function", k + " 缺 " + fn)
    })
  })
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-engine-adapter.test.js`
Expected: FAIL，报 `Cannot find module '../shared/games/engine-adapter.js'`

- [ ] **Step 3: 写实现**

创建 `apps/web/shared/games/engine-adapter.js`：

```js
"use strict"
/**
 * engine-adapter.js —— 把现有 4 个引擎包成统一契约
 *
 * 现有引擎各有各的导出（snake 导出 7 个函数、match3 导出 30+ 个），
 * 没有统一契约。新的 13 个引擎按统一契约写；旧的走这里包一层。
 *
 * 统一契约：
 *   init(opts)       → { state }
 *   move(state, act) → { state, events }
 *   tick(state, dt)  → { state, events }
 *   score(state)     → number
 *   isOver(state)    → boolean
 *   isWin(state)     → boolean
 */

const snake = require("./snake.js")
const game2048 = require("./game2048.js")
const sudoku = require("./sudoku.js")
const match3 = require("./match3.js")

/**
 * 空事件。
 * @returns {Array<object>}
 */
function noEvents () { return [] }

/**
 * 取适配器。
 * @param {string} game
 * @returns {object}
 */
function getAdapter (game) {
  const a = ADAPTERS[game]
  if (!a) throw new Error("没有这个游戏的适配器：" + game)
  return a
}

/** 4 个旧引擎的适配器 */
const ADAPTERS = {
  snake: {
    init: function () {
      // createInitialState() 无参；tick(state) 无 dt 参数，原地改 state
      return { state: snake.createInitialState() }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "setDirection") {
        // setDirection(state, newDir) 返回 undefined —— 原地改 state
        snake.setDirection(state, act.dir)
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state, dt) {
      // tick(state) 返回 undefined —— 原地改 state
      snake.tick(state)
      const events = []
      if (state.isGameOver) {
        events.push({ type: "snake.gameOver", score: state.score || 0 })
      }
      return { state: state, events: events }
    },
    score: function (state) { return Number(state.score) || 0 },
    isOver: function (state) { return !!state.isGameOver },
    isWin: function () { return false }
  },

  game2048: {
    init: function () {
      return { state: game2048.createInitialState(0) }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "move") {
        // move(state, direction) 返回 {moved, mergedTile}，state 原地改
        const result = game2048.move(state, act.dir)
        const events = []
        if (result && result.mergedTile) {
          events.push({ type: "game2048.merge", tileValue: result.mergedTile })
        }
        return { state: state, events: events }
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    // state.isGameOver 才是「不能动了」的标志，keepGoing 是「还能继续操作」
    isOver: function (state) { return !!state.isGameOver },
    isWin: function () { return false }
  },

  sudoku: {
    init: function (opts) {
      const o = opts || {}
      // createInitialState(difficulty)
      return { state: sudoku.createInitialState(o.difficulty || o.chapter || 1) }
    },
    move: function (state, action) {
      const act = action || {}
      let next = state
      if (act.type === "placeNumber") {
        // placeNumber(state, num) —— 在光标处放，不是指定坐标；原地改
        sudoku.placeNumber(state, act.num)
        next = state
      } else if (act.type === "eraseCell") {
        sudoku.eraseCell(state)
        next = state
      } else if (act.type === "hint") {
        sudoku.hint(state)
        next = state
      } else if (act.type === "selectNumber") {
        sudoku.selectNumber(state, act.num)
        next = state
      }
      const events = []
      if (next && next.isGameOver) {
        events.push({ type: "sudoku.complete", hintCount: next.hintCount || 0 })
      }
      return { state: next, events: events }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    isOver: function (state) { return !!state.isGameOver },
    isWin: function (state) { return !!state.isGameOver }
  },

  match3: {
    init: function (opts) {
      const o = opts || {}
      // createGameState(level, earnedStars, unlockedChapters)
      return { state: match3.createGameState(o.level || 1, o.stars || {}, o.unlocked || undefined) }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "swap" && act.pos1 && act.pos2) {
        // doSwap(board, pos1, pos2) —— pos 是 "row,col" 字符串
        match3.doSwap(state.board, act.pos1, act.pos2)
        const events = []
        if (state.completed) events.push({ type: "match3.complete", stars: state.stars || 0 })
        return { state: state, events: events }
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    isOver: function (state) { return !!state.completed },
    isWin: function (state) { return !!state.completed }
  }
}

module.exports = { ADAPTERS: ADAPTERS, getAdapter: getAdapter }
```

- [ ] **Step 4: 跑测试，按实际导出修正**

Run: `cd apps/web && node tests/games-engine-adapter.test.js`
Expected: PASS，11 个用例全过

**这份计划里的适配器代码是实测过的** —— 写计划时把代码抽出来真跑过，
按实际引擎导出修正过这几处（照抄即可，不要改回原来的写法）：

| 引擎 | 实际导出形状 | 踩过的坑 |
|---|---|---|
| `snake` | `tick(state)` **无 dt 参数**、返回 `undefined`（原地改）<br>`setDirection(state, dir)` 返回 `undefined`（原地改） | 以为它返回新 state → `move 没给 state` |
| `game2048` | `move(state, dir)` 返回 `{moved, mergedTile}`，原地改 state<br>结束标志是 `state.isGameOver`，**不是** `!keepGoing(state)` | 用 `keepGoing` 判断 → 开局就判「已结束」 |
| `sudoku` | `placeNumber(state, num)` **只 2 个参数**（在光标处放，不是指定坐标）<br>结束标志是 `state.isGameOver` | 传了 4 个参数 → `move 没给 state` |
| `match3` | 没有 `createInitialState`，是 `createGameState(level, stars, unlocked)`<br>交换是 `doSwap(board, pos1, pos2)`，pos 是 `"row,col"` 字符串 | 按别的游戏的名字写 → 直接崩 |

**如果测试失败**：对着 `shared/games/{snake,game2048,sudoku,match3}.js`
的实际导出改适配器，**不要改测试来迁就实现**。

- [ ] **Step 4.5: 跑一遍真机验证（可选但推荐）**

把适配器代码抽出来在 Node 里真跑一遍，确认四个游戏都能 init/move/tick：

```js
// 临时脚本，跑完删掉
const { getAdapter } = require("./apps/web/shared/games/engine-adapter.js")
;["snake", "game2048", "sudoku", "match3"].forEach(function (k) {
  const a = getAdapter(k)
  const r = a.init({})
  if (!r.state) throw new Error(k + " init 没给 state")
  console.log(k, "ok")
})
```

Expected: 四行 `ok`

- [ ] **Step 5: 提交**

```bash
git add apps/web/shared/games/engine-adapter.js apps/web/tests/games-engine-adapter.test.js
git commit -m "feat(games): 引擎适配层 —— 把 4 个旧引擎包成统一契约"
```

---

## Task 7: 排行榜页与历史记录页

**Files:**
- Create: `apps/web/web/games/pages/leaderboard.js`
- Create: `apps/web/web/games/pages/history.js`
- Modify: `apps/web/web/games/browser.js`
- Modify: `apps/web/web/games/router.js`
- Modify: `apps/web/web/games/style.css`
- Test: `apps/web/tests/games-pages.test.js`

**Interfaces:**
- Consumes: `api` from `shared/games/api.js`（Task 4）
- Produces:
  - 页面 `/games/pages/leaderboard` — 数据 `{game, scores[], stats}`
  - 页面 `/games/pages/history` — 数据 `{game, history[]}`

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-pages.test.js`：

```js
"use strict"
/**
 * games-pages.test.js —— 排行榜页与历史记录页
 */

const test = require("node:test")
const assert = require("node:assert")
const path = require("node:path")

const PAGE = require("../web/games/pages/leaderboard.js")
const HISTORY_PAGE = require("../web/games/pages/history.js")

/** 假 api */
function fakeApi (payload) {
  const p = payload || {}
  return {
    getScores: function () { return Promise.resolve(p.scores || []) },
    getStats: function () { return Promise.resolve(p.stats || {}) },
    getHistory: function () { return Promise.resolve(p.history || []) },
    getOverview: function () { return Promise.resolve(p.overview || {}) }
  }
}

test("排行榜页有初始 data", function () {
  assert.strictEqual(PAGE.data.title, "排行榜")
  assert.ok(Array.isArray(PAGE.data.scores))
})

test("排行榜页 render 出行", function () {
  const page = Object.assign({}, PAGE, { data: Object.assign({}, PAGE.data, {
    scores: [{ id: 1, score: 300, playedAt: 1, level: 3 }],
    stats: { best: 300, plays: 5, avg: 120, rank: 1 }
  }) })
  const node = page.render(page.data)
  assert.ok(node, "应渲染出节点")
})

test("排行榜页刷新后拿到数据", async function () {
  const page = Object.assign({}, PAGE)
  page.state = Object.assign({}, PAGE.data)
  page.setData = function (patch) { Object.assign(this.state, patch) }
  page.refresh = PAGE.refresh
  page.api = fakeApi({ scores: [{ id: 1, score: 100 }], stats: { best: 100 } })
  await page.refresh()
  assert.strictEqual(page.state.scores.length, 1)
  assert.strictEqual(page.state.stats.best, 100)
})

test("历史页有初始 data", function () {
  assert.strictEqual(HISTORY_PAGE.data.title, "历史记录")
  assert.ok(Array.isArray(HISTORY_PAGE.data.history))
})

test("历史页刷新后拿到数据", async function () {
  const page = Object.assign({}, HISTORY_PAGE)
  page.state = Object.assign({}, HISTORY_PAGE.data)
  page.setData = function (patch) { Object.assign(this.state, patch) }
  page.refresh = HISTORY_PAGE.refresh
  page.api = fakeApi({ history: [{ id: 1, score: 50, playedAt: 1 }] })
  await page.refresh()
  assert.strictEqual(page.state.history.length, 1)
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-pages.test.js`
Expected: FAIL，报 `Cannot find module '../web/games/pages/leaderboard.js'`

- [ ] **Step 3: 写排行榜页**

创建 `apps/web/web/games/pages/leaderboard.js`：

```js
"use strict"
/**
 * leaderboard —— 排行榜
 *
 * 每个游戏一张榜，显示前 20 名 + 自己的统计（最高分、名次、局数、平均分）。
 * 数据来自 /api/games/scores 与 /api/games/scores/stats。
 */

const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")

/** 可选的游戏（与游戏中心的入口一致） */
const GAMES = [
  { key: "snake", label: "贪吃蛇" },
  { key: "game2048", label: "2048" },
  { key: "sudoku", label: "数独" },
  { key: "match3", label: "消消乐" }
]

const PAGE = {
  data: {
    title: "排行榜",
    game: "snake",
    games: GAMES,
    scores: [],
    stats: {},
    loading: false
  },

  onMount: function () {
    this.refresh()
  },

  render: function (state) {
    const self = this

    const picker = ui.el("select", { class: "game-select" })
    ;(state.games || []).forEach(function (g) {
      const opt = ui.el("option", { value: g.key, text: g.label })
      if (g.key === state.game) opt.setAttribute("selected", "selected")
      picker.appendChild(opt)
    })
    picker.addEventListener("change", function (e) {
      self.onPickGame(e.currentTarget.value)
    })

    const rows = (state.scores || []).map(function (s, i) {
      const rank = i + 1
      return ui.el("div", { class: "game-rank-row" + (rank === 1 ? " is-top" : "") }, [
        ui.el("span", { class: "game-rank-no", text: String(rank) }),
        ui.el("span", { class: "game-rank-score", text: String(s.score) }),
        ui.el("span", { class: "game-rank-meta", text: formatTime(s.playedAt) + (s.level ? " · 等级 " + s.level : "") })
      ])
    })

    const stats = state.stats || {}
    const footer = ui.el("div", { class: "game-rank-foot" }, [
      ui.el("span", { text: "最高 " + (stats.best || 0) + " 分" }),
      ui.el("span", { text: "第 " + (stats.rank || 1) + " 名" }),
      ui.el("span", { text: "共 " + (stats.plays || 0) + " 局" }),
      ui.el("span", { text: "平均 " + (stats.avg || 0) + " 分" })
    ])

    return ui.el("div", { class: "games-page" }, [
      ui.pageHead({ eyebrow: "排行榜", title: state.title, sub: "每一局都记着" }),
      ui.el("div", { class: "game-toolbar" }, [picker]),
      ui.panel({
        title: (state.games || []).filter(function (g) { return g.key === state.game })
          .map(function (g) { return g.label })[0] || "成绩",
        children: rows.length
          ? ui.el("div", { class: "game-rank-list" }, rows)
          : ui.empty("还没有成绩", "去玩一局，这里就有记录了")
      }),
      ui.el("div", { class: "game-rank-foot-wrap" }, [footer])
    ])
  },

  /**
   * 拉数据。
   * @returns {Promise}
   */
  refresh: function () {
    const self = this
    const api = this.api || require("../../../shared/games/api.js")
    this.setData({ loading: true })
    return Promise.all([
      api.getScores(this.state.game, 20),
      api.getStats(this.state.game)
    ]).then(function (res) {
      self.setData({ scores: res[0], stats: res[1], loading: false })
    }).catch(function (err) {
      self.setData({ loading: false })
      platform.showToast({ title: "读不到排行榜：" + (err && err.message ? err.message : "未知错误") })
    })
  },

  /**
   * 换游戏。
   * @param {string} game
   */
  onPickGame: function (game) {
    this.setData({ game: game, scores: [], stats: {} })
    this.refresh()
  }
}

/**
 * 时间戳转可读串。
 * @param {number} ts
 * @returns {string}
 */
function formatTime (ts) {
  if (!ts) return ""
  const d = new Date(ts)
  const pad = function (n) { return n < 10 ? "0" + n : String(n) }
  return (d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes())
}

module.exports = PAGE
```

- [ ] **Step 4: 写历史记录页**

创建 `apps/web/web/games/pages/history.js`：

```js
"use strict"
/**
 * history —— 历史记录
 *
 * 与排行榜分开：排行榜按分数排看最高，历史按时间排看过程。
 */

const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")

const GAMES = [
  { key: "snake", label: "贪吃蛇" },
  { key: "game2048", label: "2048" },
  { key: "sudoku", label: "数独" },
  { key: "match3", label: "消消乐" }
]

const PAGE = {
  data: {
    title: "历史记录",
    game: "",
    games: GAMES,
    history: [],
    loading: false
  },

  onMount: function () {
    this.refresh()
  },

  render: function (state) {
    const self = this

    const picker = ui.el("select", { class: "game-select" })
    const all = ui.el("option", { value: "", text: "全部游戏" })
    picker.appendChild(all)
    ;(state.games || []).forEach(function (g) {
      const opt = ui.el("option", { value: g.key, text: g.label })
      if (g.key === state.game) opt.setAttribute("selected", "selected")
      picker.appendChild(opt)
    })
    picker.addEventListener("change", function (e) {
      self.onPickGame(e.currentTarget.value)
    })

    const rows = (state.history || []).map(function (h) {
      const d = new Date(h.playedAt)
      const pad = function (n) { return n < 10 ? "0" + n : String(n) }
      const when = (d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes())
      return ui.el("div", { class: "game-hist-row" }, [
        ui.el("span", { class: "game-hist-when", text: when }),
        ui.el("span", { class: "game-hist-game", text: h.game }),
        ui.el("span", { class: "game-hist-score", text: String(h.score) }),
        ui.el("span", { class: "game-hist-meta", text: "用时 " + formatDuration(h.durationMs) })
      ])
    })

    return ui.el("div", { class: "games-page" }, [
      ui.pageHead({ eyebrow: "历史记录", title: state.title, sub: "按时间倒序" }),
      ui.el("div", { class: "game-toolbar" }, [picker]),
      ui.panel({
        title: "每一局",
        children: rows.length
          ? ui.el("div", { class: "game-hist-list" }, rows)
          : ui.empty("还没有记录", "玩一局就有了")
      })
    ])
  },

  /**
   * 拉数据。
   * @returns {Promise}
   */
  refresh: function () {
    const self = this
    const api = this.api || require("../../../shared/games/api.js")
    this.setData({ loading: true })
    return api.getHistory({ game: this.state.game || undefined, limit: 200 })
      .then(function (list) {
        self.setData({ history: list, loading: false })
      })
      .catch(function (err) {
        self.setData({ loading: false })
        platform.showToast({ title: "读不到历史记录：" + (err && err.message ? err.message : "未知错误") })
      })
  },

  /**
   * 换游戏。
   * @param {string} game
   */
  onPickGame: function (game) {
    this.setData({ game: game, history: [] })
    this.refresh()
  }
}

/**
 * 毫秒转 时:分:秒。
 * @param {number} ms
 * @returns {string}
 */
function formatDuration (ms) {
  const total = Math.floor((Number(ms) || 0) / 1000)
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  const pad = function (n) { return n < 10 ? "0" + n : String(n) }
  if (h > 0) return h + ":" + pad(m) + ":" + pad(s)
  return m + ":" + pad(s)
}

module.exports = PAGE
```

- [ ] **Step 5: 挂路由**

`apps/web/web/games/router.js` 的 `ROUTES` 里加：

```js
  "/pages/leaderboard": function () { return require("./pages/leaderboard.js") },
  "/pages/history": function () { return require("./pages/history.js") },
```

`apps/web/web/games/browser.js` 的 `PAGES` 里加：

```js
    "/pages/leaderboard": "/games/pages/leaderboard.js",
    "/pages/history": "/games/pages/history.js",
```

`browser.js` 的 `PRELOAD` 数组里加：

```js
    "/shared/games/api.js",
```

- [ ] **Step 6: 加样式**

在 `apps/web/web/games/style.css` 末尾追加：

```css
/* ============ 排行榜与历史记录 ============ */

.game-toolbar {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
}

.game-select {
  background: var(--bg-inset);
  border: 1px solid var(--border-strong);
  border-radius: var(--r-sm);
  padding: 7px 10px;
  font-size: 14px;
  color: var(--text-primary);
}

.game-rank-list,
.game-hist-list {
  display: flex;
  flex-direction: column;
}

.game-rank-row,
.game-hist-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 9px 0;
  border-bottom: 1px solid var(--border);
  font-size: 14px;
}

.game-rank-row:last-child,
.game-hist-row:last-child {
  border-bottom: none;
}

.game-rank-no {
  flex: 0 0 28px;
  font-weight: 650;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.game-rank-row.is-top .game-rank-no {
  color: var(--warn);
}

.game-rank-row.is-top .game-rank-score {
  color: var(--warn);
}

.game-rank-score {
  flex: 0 0 80px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}

.game-rank-meta,
.game-hist-meta {
  margin-left: auto;
  color: var(--text-muted);
  font-size: 12.5px;
}

.game-rank-foot-wrap {
  margin-top: 12px;
}

.game-rank-foot {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  padding: 12px 16px;
  background: var(--bg-subtle);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  font-size: 13px;
  color: var(--text-secondary);
}

.game-hist-when {
  flex: 0 0 100px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

.game-hist-game {
  flex: 0 0 100px;
  color: var(--text-muted);
  font-size: 13px;
}

.game-hist-score {
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}
```

- [ ] **Step 7: 跑测试确认通过**

Run: `cd apps/web && node tests/games-pages.test.js`
Expected: PASS，5 个用例全过

- [ ] **Step 8: 提交**

```bash
git add apps/web/web/games/pages/leaderboard.js apps/web/web/games/pages/history.js apps/web/web/games/browser.js apps/web/web/games/router.js apps/web/web/games/style.css apps/web/tests/games-pages.test.js
git commit -m "feat(games): 排行榜页与历史记录页"
```

---

## Task 8: 现有 4 个游戏接库 + 游戏中心汇总改造

**Files:**
- Modify: `apps/web/web/games/pages/index.js`
- Modify: `apps/web/web/games/pages/snake.js`
- Modify: `apps/web/web/games/pages/game2048.js`
- Modify: `apps/web/web/games/pages/sudoku.js`
- Modify: `apps/web/web/games/pages/match3.js`
- Modify: `apps/web/shared/games/storage.js`
- Modify: `apps/web/shared/games/achievements.js`
- Test: `apps/web/tests/games-storage-migration.test.js`

**Interfaces:**
- Consumes: `api`、`migrateFromLocalStorage`、`computeScore`（Task 1/4/5）
- Produces:
  - `storage.js` 新增 `migrateToDatabase(api) → Promise<object>` —— 读老数据并迁移
  - 4 个游戏页在结算时调 `api.saveScore(...)`

- [ ] **Step 1: 写失败的测试**

创建 `apps/web/tests/games-storage-migration.test.js`：

```js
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
  const api = {
    saveScore: function (rec) { calls.push(rec); return Promise.resolve({ id: 1, rank: 1, isBest: true, score: rec.score }) },
    saveProgress: function () { return Promise.resolve(true) },
    unlockAchievement: function () { return Promise.resolve(true) }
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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/web && node tests/games-storage-migration.test.js`
Expected: FAIL，报 `storage.migrateToDatabase is not a function`

- [ ] **Step 3: 在 storage.js 加迁移入口**

在 `apps/web/shared/games/storage.js` 末尾、`module.exports` 之前加：

```js
// ==================== 迁移到数据库 ====================

/**
 * 把老 localStorage 数据迁到数据库。
 *
 * 迁移后老键会被删掉。老数据只存了最高分、没有完整历史，
 * 所以迁过去是一条记录而非完整历史。
 *
 * @param {object} api shared/games/api.js
 * @param {object} [storage] 类似 localStorage 的对象，默认全局 localStorage
 * @returns {Promise<{migrated:boolean, scores:number, progress:number, achievements:number}>}
 */
function migrateToDatabase (api, storage) {
  const migrate = require('./migrate.js')
  return migrate.migrateFromLocalStorage(api, storage)
}
```

并把 `module.exports` 加上 `migrateToDatabase: migrateToDatabase`。

- [ ] **Step 4: 跑测试确认通过**

Run: `cd apps/web && node tests/games-storage-migration.test.js`
Expected: PASS，3 个用例全过

- [ ] **Step 5: 游戏中心首页汇总改走 API**

改 `apps/web/web/games/pages/index.js` 的 `refresh`：

```js
  /** 读汇总数据 */
  refresh: function () {
    const self = this
    const api = this.api || require("../../../shared/games/api.js")
    return api.getOverview().then(function (overview) {
      const bestMap = {
        snake: "最高 " + ((overview.snake && overview.snake.best) || 0) + " 分 · " +
               ((overview.snake && overview.snake.plays) || 0) + " 局",
        game2048: "最高 " + ((overview.game2048 && overview.game2048.best) || 0) + " 分 · " +
               ((overview.game2048 && overview.game2048.plays) || 0) + " 局",
        sudoku: "最高 " + ((overview.sudoku && overview.sudoku.best) || 0) + " 分 · " +
               ((overview.sudoku && overview.sudoku.plays) || 0) + " 局",
        match3: "最高 " + ((overview.match3 && overview.match3.best) || 0) + " 分 · " +
               ((overview.match3 && overview.match3.plays) || 0) + " 局"
      }
      self.setData({
        entries: ENTRIES.map(function (e) {
          return {
            key: e.key, label: e.label, emoji: e.emoji, desc: e.desc,
            path: e.path, best: bestMap[e.key] || "还没玩过"
          }
        }),
        unlockedCount: (overview.achievementUnlocked) || 0,
        achievementTotal: achievements.ALL_IDS.length
      })
    }).catch(function () {
      // 读不到就用空汇总，页面仍可显示
      self.setData({
        entries: ENTRIES.map(function (e) {
          return { key: e.key, label: e.label, emoji: e.emoji, desc: e.desc, path: e.path, best: "读不到成绩" }
        }),
        unlockedCount: 0,
        achievementTotal: achievements.ALL_IDS.length
      })
    })
  },
```

并在页面的 `onMount` 里，刷新前先跑一次迁移：

```js
  onMount: function () {
    const self = this
    const storage = require("../../../shared/games/storage.js")
    const api = this.api || require("../../../shared/games/api.js")
    storage.migrateToDatabase(api).then(function () {
      self.refresh()
    }).catch(function () {
      self.refresh()
    })
  },
```

同时在游戏中心首页加两个入口卡片（排行榜 / 历史记录）。在 `render` 返回的
`ui.el("div", { class: "games-page" }, [...])` 里，把成就面板之前插入：

```js
      ui.el("div", { class: "game-grid" }, [
        ui.el("a", { class: "game-entry", href: "/games/pages/leaderboard" }, [
          ui.el("span", { class: "game-entry-label", text: "🏆 排行榜" }),
          ui.el("span", { class: "game-entry-desc", text: "每个游戏一张榜 · 自己的历史成绩" })
        ]),
        ui.el("a", { class: "game-entry", href: "/games/pages/history" }, [
          ui.el("span", { class: "game-entry-label", text: "📜 历史记录" }),
          ui.el("span", { class: "game-entry-desc", text: "按时间倒序 · 每一局都在" })
        ])
      ]),
```

- [ ] **Step 6: 4 个游戏页结算时写库**

对 `snake.js`、`game2048.js`、`sudoku.js`、`match3.js` 四个页面，
在**游戏结束**的处理函数里加写库。以 `snake.js` 为例（其余三个同理，
各自的结束函数名不同）：

```js
  /**
   * 记录本局成绩。
   * @param {number} score
   * @param {number} durationMs
   */
  saveResult: function (score, durationMs) {
    const api = this.api || require("../../../shared/games/api.js")
    const { computeScore } = require("../../../shared/games/scoring.js")
    const final = computeScore({ base: score, durationMs: durationMs })
    return api.saveScore({
      game: "snake",
      score: final,
      durationMs: durationMs
    }).then(function (r) {
      if (r.isBest) {
        platform.showToast({ title: "新纪录！" + final + " 分", icon: "success" })
      }
      return r
    }).catch(function () {
      // 写库失败不打断游戏
    })
  },
```

**注意**：具体插到哪个函数、要传什么参数，按各页面实际的结束流程定。
先读那 4 个页面文件，找到「游戏结束」的分支再插。

- [ ] **Step 7: 跑全量测试**

Run: `cd apps/web && node tests/run-all.js`
Expected: 全部通过，退出码 0

- [ ] **Step 8: 真机验一遍**

Run: `node apps/web/server/main.js`（另开一个终端）

打开 `http://127.0.0.1:5173/games/pages/snake`，玩一局死了，然后：

```bash
curl "http://127.0.0.1:5173/api/games/scores?game=snake"
```

Expected: 返回 `{"ok":true,"scores":[{"score":...}]}`，有一条刚写的记录

再打开 `http://127.0.0.1:5173/games/pages/leaderboard`，
Expected: 榜上有那一局

- [ ] **Step 9: 提交**

```bash
git add apps/web/shared/games/storage.js apps/web/web/games/pages/index.js apps/web/web/games/pages/snake.js apps/web/web/games/pages/game2048.js apps/web/web/games/pages/sudoku.js apps/web/web/games/pages/match3.js apps/web/tests/games-storage-migration.test.js
git commit -m "feat(games): 现有 4 个游戏接库，游戏中心加排行榜与历史入口"
```

---

## Task 9: 启动时建数据目录 + 打包适配

**Files:**
- Modify: `apps/web/server/main.js`
- Modify: `apps/web/installer/launch.js`
- Modify: `apps/web/installer/build.js`

**Interfaces:**
- Consumes: `defaultDbPath()` from `server/games-db.js`
- Produces:
  - 安装后数据库落在 `%LOCALAPPDATA%\WorkbenchApp\games.db`

- [ ] **Step 1: 改 main.js 的数据库路径**

在 `apps/web/server/main.js` 的 `main()` 里，`const app = createApp()` 之前加：

```js
  // 数据库目录：安装后指向安装目录，开发时在 apps/web/data/
  if (!process.env.GAMES_DB_PATH) {
    const { defaultDbPath } = require("./games-db.js")
    process.env.GAMES_DB_PATH = defaultDbPath()
  }
```

- [ ] **Step 2: 改启动器指向安装目录**

在 `apps/web/installer/launch.js` 里，给服务进程加 `GAMES_DB_PATH` 环境变量。
找到 `startServer` 里 spawn 的地方（`spawn(nodeExe, [entry], { detached: true, ... })`），
把环境变量补上：

```js
      env: Object.assign({}, process.env, {
        PORT: String(port),
        AI_TIMER_ROOT: path.join(HOME, "ai-timer"),
        GAMES_DB_PATH: path.join(HOME, "games.db")
      }),
```

（`HOME` 与 `AI_TIMER_ROOT` 的写法照该文件已有的来，别新造变量名。）

- [ ] **Step 3: 打包时带上数据库目录**

在 `apps/web/installer/build.js` 的 `stageApp()` 里，**不要**拷数据库文件
（开发期的脏数据不该进安装包）。但要确保安装后目录能建 —— 那是启动器的事。

**确认一件事**：`apps/web/data/` 在 `.gitignore` 里，安装包是从
`apps/web/{server,shared,web}` 拷的，`data/` 不在其中，所以天然不会带上。
**不需要改 build.js**，只验证这一点。

- [ ] **Step 4: 跑全量测试**

Run: `cd apps/web && node tests/run-all.js`
Expected: 全部通过，退出码 0

- [ ] **Step 5: 重建安装包并装一次验证**

```bash
node apps/web/installer/build.js
```

Expected: 产物 `build/apps-web/工作台-1.0.0-安装包.exe`

静默安装后启动：

```powershell
& "$env:LOCALAPPDATA\Programs\WorkbenchApp\node.exe" `
  "$env:LOCALAPPDATA\Programs\WorkbenchApp\launch.js"
```

Expected: 输出「就绪：http://127.0.0.1:517x/」

然后查数据库文件是否落在安装目录：

```powershell
Test-Path "$env:LOCALAPPDATA\Programs\WorkbenchApp\games.db"
```

Expected: `True`

- [ ] **Step 6: 提交**

```bash
git add apps/web/server/main.js apps/web/installer/launch.js
git commit -m "feat(games): 数据库路径 —— 安装后落在安装目录"
```

---

## 验收清单（第 0 批完成的标准）

- [ ] `cd apps/web && node tests/run-all.js` 退出码 0，新增 6 个测试套件全过
- [ ] `node apps/web/server/main.js` 起得来，`/api/games/overview` 返回 `{"ok":true,...}`
- [ ] 游戏中心首页显示每个游戏的最高分与局数
- [ ] 玩一局贪吃蛇 → 排行榜页有这一局 → 历史记录页有这一局
- [ ] 破纪录时弹「新纪录！N 分」
- [ ] 老的 localStorage 数据迁移进库，老键被删
- [ ] 装完的应用，数据库落在 `%LOCALAPPDATA%\WorkbenchApp\games.db`
- [ ] 卸载时数据库文件被删（或者明确保留，由用户决定）
- [ ] `build/apps-web/工作台-1.0.0-安装包.exe` 重建成功

---

## 后续批次（不在本计划内）

第 0 批完成后，按设计文档第 11 节继续：

- **第 1 批**：俄罗斯方块、推箱子、扫雷（引擎按统一契约写）
- **第 2 批**：连连看、数字华容道、记忆翻牌、打砖块
- **第 3 批**：太空侵略者、吃豆人、黑白棋
- **第 4 批**：五子棋（AI）、迷宫寻宝、打地鼠

每批一个独立计划，沿用本计划的 Task 结构：
引擎（纯逻辑 + 单测）→ 页面（渲染 + 输入）→ 接库（结算写分）→ 样式。
