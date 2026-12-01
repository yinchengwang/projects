"use strict"
/**
 * games-db.js —— 游戏数据持久化（SQLite）
 *
 * 用 Node 24 内置的 node:sqlite，零第三方依赖。
 *
 * 数据库路径：环境变量 GAMES_DB_PATH 优先（启动器注入的安装目录），
 * 否则由配置层的 dataDir 派生（UPUP_DATA_DIR，默认 apps/upup/data）。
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
  MIGRATED_FROM,
  MIGRATION_ITEM_KEY,
  isAllowedMetaKey,
  isValidMigrationItemKey,
  scoreMigrationItemKey
} = require("../shared/games/constants.js")

/** 建表语句 */
const SCHEMA = `
CREATE TABLE IF NOT EXISTS scores (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id     INTEGER NOT NULL DEFAULT 0,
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
  user_id    INTEGER NOT NULL DEFAULT 0,
  game       TEXT NOT NULL,
  key        TEXT NOT NULL,
  value      TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, game, key)
);

CREATE TABLE IF NOT EXISTS achievements (
  user_id    INTEGER NOT NULL DEFAULT 0,
  id         TEXT NOT NULL,
  unlocked_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, id)
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
`

/**
 * 算出数据库文件路径。
 * @returns {string}
 */
function defaultDbPath () {
  if (process.env.GAMES_DB_PATH) return process.env.GAMES_DB_PATH
  // 与 config.js 共用 UPUP_DATA_DIR/默认 data 目录，避免两处各算一套路径。
  const { loadConfig } = require("./config.js")
  const dir = loadConfig(process.env).dataDir
  fs.mkdirSync(dir, { recursive: true })
  return path.join(dir, "games.db")
}

/**
 * 判断 detail 是不是「老版本迁移写的行」。
 *
 * 老版本的迁移只往 scores 表写「某游戏的最高分」这一类成绩，
 * detail 里只有 { migrated: true, from: "localStorage" }，没有条目标识。
 *
 * @param {object} detail detail 对象（可能是 undefined）
 * @returns {boolean} 是不是老版本迁移写的行
 */
function isLegacyMigratedRow (detail) {
  if (!detail || typeof detail !== "object") return false
  if (detail.migrated !== true) return false
  return detail.from === MIGRATED_FROM
}

/**
 * 从 detail 里取出迁移条目标识。
 *
 * 只有同时满足三个条件才算「迁移成绩」：
 * 1. detail 里有 migrated 标记且值为 from:"localStorage"；
 * 2. detail 里有条目标识字段（itemKey）；
 * 3. 条目标识通过了合法性校验（非空、长度合规、字符集受限）。
 *
 * 正常游戏写入的成绩没有这些字段 → 返回 null → 走裸 INSERT，不参与去重。
 *
 * @param {object} detail detail 对象（可能是 undefined）
 * @returns {string|null} 条目标识，不是迁移成绩时返回 null
 */
function migrationItemKey (detail) {
  if (!detail || typeof detail !== "object") return null
  if (detail.migrated !== true) return null
  if (detail.from !== MIGRATED_FROM) return null
  const itemKey = detail[MIGRATION_ITEM_KEY]
  if (typeof itemKey !== "string") return null
  if (!isValidMigrationItemKey(itemKey)) return null
  return itemKey
}

/**
 * 给 scores 表加上「迁移条目标识」列与唯一索引。
 *
 * 幂等：可以反复调用。
 *
 * 四步，顺序不能换：
 * 1. 加列（已存在会抛「duplicate column name」，忽略即可）；
 * 2. **合并历史重复行 + 回填** —— 把 detail 里的条目标识（老行按 score:<游戏名> 反推）
 *    写进新列，并把同 (game, 条目标识) 的多行归并成一行（分数取最高）。
 *    先合并后回填：合并完同一标识就只剩一行，回填时不会再撞唯一约束。
 * 3. 加唯一索引 —— 库里若还有同 (game, 条目标识) 的两行，
 *    CREATE UNIQUE INDEX 会失败；失败只记警告（退化成「没有去重」）。
 *
 * 只处理「迁移来的行」（detail 里带 migrated 标记），
 * 正常游戏写入的行不受影响 —— 每一局都是独立的一局，不能去重。
 *
 * **这一步的任何一步都不允许把异常抛给调用方**：
 * 开库失败意味着整个游戏模块起不来，代价远大于「成绩重复」。
 * 每一步都单独 try/catch，失败只记警告并继续（退化成「没有去重」，
 * 数据还在，只是可能重复）。
 *
 * @param {object} db DatabaseSync 句柄
 */
function applyMigrationDedupSchema (db) {
  // 列不存在时才 ALTER —— 已存在会抛「duplicate column name」，忽略即可
  try {
    db.exec("ALTER TABLE scores ADD COLUMN migrated_item TEXT")
  } catch (e) {
    // 列已存在：忽略
  }

  // 归并重复行 + 回填标识 + 建唯一索引 —— 三步各自独立，
  // 任意一步失败都不能影响后面的步骤，更不能抛给调用方
  try { mergeDuplicateMigratedRows(db) } catch (e) { warnSchemaStep("合并历史重复迁移行", e) }
  try { backfillMigratedItem(db) } catch (e) { warnSchemaStep("回填迁移条目标识", e) }
  try { createMigratedItemUniqueIndex(db) } catch (e) { warnSchemaStep("建立迁移条目标识唯一索引", e) }
}

/**
 * P3b 用户隔离迁移：给成绩相关表加 user_id（老行默认 0，单机模式兼容）。
 * 幂等：列已存在就跳过。progress / achievements 的主键要带上 user_id，
 * SQLite 不能直接 ALTER 主键，所以老表重建一次再拷回数据。
 */
function migrateUserColumns (db) {
  const hasColumn = function (table, column) {
    try {
      return db.prepare("PRAGMA table_info(" + table + ")").all().some(function (r) {
        return String(r.name) === column
      })
    } catch (e) { return false }
  }

  if (!hasColumn("scores", "user_id")) {
    try { db.exec("ALTER TABLE scores ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0") } catch (e) { warnSchemaStep("scores 加 user_id", e) }
  }
  try { db.exec("CREATE INDEX IF NOT EXISTS idx_scores_user_game ON scores(user_id, game, score DESC)") } catch (e) {}

  if (!hasColumn("progress", "user_id")) {
    try {
      db.exec(`
        ALTER TABLE progress RENAME TO progress_legacy;
        CREATE TABLE progress (
          user_id INTEGER NOT NULL DEFAULT 0,
          game TEXT NOT NULL,
          key TEXT NOT NULL,
          value TEXT NOT NULL,
          updated_at INTEGER NOT NULL,
          PRIMARY KEY (user_id, game, key)
        );
        INSERT INTO progress(user_id, game, key, value, updated_at)
          SELECT 0, game, key, value, updated_at FROM progress_legacy;
        DROP TABLE progress_legacy;
      `)
    } catch (e) { warnSchemaStep("progress 重建加 user_id", e) }
  }

  if (!hasColumn("achievements", "user_id")) {
    try {
      db.exec(`
        ALTER TABLE achievements RENAME TO achievements_legacy;
        CREATE TABLE achievements (
          user_id INTEGER NOT NULL DEFAULT 0,
          id TEXT NOT NULL,
          unlocked_at INTEGER NOT NULL,
          PRIMARY KEY (user_id, id)
        );
        INSERT INTO achievements(user_id, id, unlocked_at)
          SELECT 0, id, unlocked_at FROM achievements_legacy;
        DROP TABLE achievements_legacy;
      `)
    } catch (e) { warnSchemaStep("achievements 重建加 user_id", e) }
  }
}

/**
 * 记一条 schema 迁移的警告。
 *
 * 用 console.warn 而不是抛异常 —— 开库流程不能因为历史数据的脏而整个失败。
 *
 * @param {string} step 步骤名
 * @param {Error} err 异常
 */
function warnSchemaStep (step, err) {
  const msg = err && err.message ? err.message : String(err)
  console.warn("[games-db] schema 迁移步骤失败：" + step + " —— " + msg + "（已跳过，不影响开库）")
}

/**
 * 推导一行成绩的「迁移条目标识」。
 *
 * 三种来源：
 * 1. 行里已经填了 migrated_item 列 → 直接用（上一轮迁移回填好的）；
 * 2. detail 里带 itemKey 的迁移行 → 用 detail 里的 itemKey；
 * 3. detail 里有迁移标记但**没有** itemKey 的老行 → 按 score:<游戏名> 反推。
 *    老版本的迁移只往 scores 表写「某游戏的最高分」，游戏名就是 scores.game，
 *    所以反推是唯一的、不会猜错；反推出来的标识与新版客户端写的完全一致，
 *    老行因此能被后续的新迁移命中去重。
 *
 * 正常游戏写入的行没有迁移标记 → 返回 null（不参与去重）。
 *
 * @param {object} row scores 行
 * @returns {string|null} 条目标识
 */
function deriveMigratedItem (row) {
  // 先看 detail：没有迁移标记的行一律不参与去重。
  //
  // **不能只看 migrated_item 列**：那是外部可写的列，
  // 一个正常成绩行若被外部工具误填了 migrated_item='score:snake'，
  // 就会混进合并组，被当成「迁移来的老成绩」处理（甚至被合并掉）。
  // 列里的值只对「本来就是迁移行」才有意义。
  if (!row.detail) return null
  let detail = null
  try { detail = JSON.parse(row.detail) } catch (e) { return null }
  if (!isLegacyMigratedRow(detail)) return null

  // 列里有值就采用（上一轮迁移回填好的）
  const col = row.migrated_item
  if (typeof col === "string" && col !== "" && isValidMigrationItemKey(col)) return col

  const itemKey = migrationItemKey(detail)
  if (itemKey) return itemKey
  // 老行（没有 itemKey）：按 score:<游戏名> 反推
  const guess = scoreMigrationItemKey(row.game)
  if (!isValidMigrationItemKey(guess)) return null
  return guess
}

/**
 * 合并历史重复行 + 回填「迁移条目标识」列。
 *
 * 两件事在**同一趟 JS 扫描**里做完，顺序是「先合并、后回填」：
 * 先按推导出的条目标识把重复行归并掉，剩下的行才各自回填标识 ——
 * 这样回填时同一 (game, 标识) 不会再有两行，不会撞唯一约束。
 *
 * **合并规则：分数取最高（MAX），不是取最早写入的那一行。**
 * 用户的历史成绩里分数最高的那条才是用户在意的东西，
 * 之前的实现「只留 id 最小的那行」会把高分行删掉 —— 与 upsert 的
 * score = MAX(...) 策略直接矛盾。这里改成「先聚合再写」：
 *
 * - score       = MAX(score)           —— 保住用户最高分（最重要）
 * - played_at   = MIN(played_at)        —— 与 upsert 的 MIN 一致
 * - level       = 分数最高那行的；最高分那行没有就退而取任意非空值
 * - duration_ms = 分数最高那行的（列 NOT NULL，取不到就用 0）
 * - steps       = 任意非空值（一行有、另一行没有时取有的那个，不丢互补信息）
 * - hints       = 同上
 * - detail      = 分数最高那行的（它最能代表这条最高分的细节）
 *
 * 保留行的 id 取**组内最小 id**：id 是外部可见的（接口返回里带 id），
 * 留住最小 id 等于「老 id 继续有效」，和「只留最早那条」的旧行为一致，
 * 不会让用户手里的历史 id 突然失效。
 *
 * @param {object} db DatabaseSync 句柄
 */
function mergeDuplicateMigratedRows (db) {
  // **这里刻意不写 ORDER BY**。
  //
  // 合并结果的每一个字段都是显式算出来的（分数取 MAX、时间取 MIN、
  // 保留行取组内最小 id），**没有一项依赖查询返回的顺序**，
  // 所以排序与否都不影响结果 —— 与其在这里靠 ORDER BY 兜底，
  // 不如把「与顺序无关」这件事写进代码（Math.min / 显式比较），
  // 这样才**测得出**「实现退回到依赖扫描顺序」这种退化。
  //
  // 查过 sqlite_master 的实际行为：命中一个匹配 WHERE 子句的部分索引时，
  // SQLite 会改走 "SEARCH scores USING INDEX"，返回顺序是**按索引列**排的，
  // 不是按 rowid —— 确实能把顺序打乱（见 tests/games-db.test.js 里
  // 「部分索引打乱扫描顺序时保留行仍是组内最小 id」那条用例）。
  const rows = db.prepare(
    "SELECT id, user_id, game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item " +
    "FROM scores WHERE detail IS NOT NULL AND detail <> ''"
  ).all()

  // 按 (游戏, 条目标识) 分组
  const groups = {}
  const order = []
  rows.forEach(function (row) {
    const itemKey = deriveMigratedItem(row)
    if (!itemKey) return
    const gk = Number(row.user_id || 0) + "::" + row.game + "::" + itemKey
    if (!groups[gk]) { groups[gk] = { userId: Number(row.user_id || 0), game: row.game, itemKey: itemKey, rows: [] }; order.push(gk) }
    groups[gk].rows.push(row)
  })

  const update = db.prepare(
    "UPDATE scores SET score = ?, level = ?, duration_ms = ?, steps = ?, hints = ?, " +
    "detail = ?, played_at = ?, migrated_item = ? WHERE id = ?"
  )
  const del = db.prepare("DELETE FROM scores WHERE id = ?")

  order.forEach(function (gk) {
    const g = groups[gk]
    const list = g.rows
    if (list.length === 1) {
      // 只有一行：把推导出的标识回填进去（原来可能是空的）
      const row = list[0]
      if (row.migrated_item === g.itemKey) return
      try {
        update.run(
          Number(row.score), row.level, row.duration_ms, row.steps, row.hints,
          row.detail, Number(row.played_at), g.itemKey, row.id
        )
      } catch (e) {
        // 撞唯一约束（索引已存在且这个标识已被别的行占了）→ 跳过，不影响其余行
      }
      return
    }

    // 分数最高的那一行（并列时取 id 最小的，保证结果稳定）
    //
    // 「并列取 id 最小」这条规则**显式写在这里**，不依赖查询返回顺序 ——
    // 查询顺序会随 SQLite 选不选索引而变（见上面的说明）。
    let best = list[0]
    list.forEach(function (r) {
      const rs = Number(r.score) || 0
      const bs = Number(best.score) || 0
      if (rs > bs || (rs === bs && Number(r.id) < Number(best.id))) best = r
    })

    // 最早的时间（与 upsert 的 MIN 一致；并列时取 id 最小的）
    let earliest = list[0]
    list.forEach(function (r) {
      const rt = Number(r.played_at)
      const bt = Number(earliest.played_at)
      if (rt < bt || (rt === bt && Number(r.id) < Number(earliest.id))) earliest = r
    })

    // 互补字段：优先取分数最高那行的，没有就取任意一行的非空值。
    // 「任意一行」取 **id 最小的那个** —— 结果与查询顺序无关。
    const pickNotNull = function (field) {
      if (best[field] !== null && best[field] !== undefined) return best[field]
      let picked = null
      let pickedId = Infinity
      for (const r of list) {
        if (r[field] === null || r[field] === undefined) continue
        const rid = Number(r.id)
        if (rid < pickedId) { pickedId = rid; picked = r[field] }
      }
      return picked
    }

    // 保留行的 id = **组内最小 id**（不是查询结果第一行的 id ——
    // 查询顺序不由我们决定，可能是索引顺序，也可能是别的）
    const keepId = Math.min.apply(null, list.map(function (r) { return Number(r.id) }))
    const merged = {
      score: Math.max.apply(null, list.map(function (r) { return Number(r.score) || 0 })),
      level: pickNotNull("level"),
      duration_ms: best.duration_ms === null || best.duration_ms === undefined
        ? 0
        : Number(best.duration_ms),
      steps: pickNotNull("steps"),
      hints: pickNotNull("hints"),
      detail: best.detail === null || best.detail === undefined ? earliest.detail : best.detail,
      played_at: Number(earliest.played_at)
    }

    // 先把保留行改成聚合后的值，再删掉其余行 —— 顺序反了会丢数据
    try {
      update.run(
        merged.score,
        merged.level,
        merged.duration_ms,
        merged.steps,
        merged.hints,
        merged.detail,
        merged.played_at,
        g.itemKey,
        keepId
      )
    } catch (e) {
      // 撞唯一约束（同一个标识已被别的行占了）→ **跳过这一组**，不删它的行。
      //
      // 关键是**不能让异常冒出去**：冒出去会被 applyMigrationDedupSchema 捕获，
      // 整个合并步骤**半途中止** —— 后面还没处理的组一行都没处理，
      // 「重复行清不掉」的范围从一个组扩大到所有后续组。
      // 这里 return 掉这一组，循环继续处理后面的组。
      return
    }
    list.forEach(function (r) {
      if (Number(r.id) === keepId) return
      del.run(r.id)
    })
  })
}

/**
 * 回填「迁移条目标识」列。
 *
 * mergeDuplicateMigratedRows 已经把该填的都填了；这里是兜底 ——
 * 处理「detail 为空但行里已经有 migrated_item 列」这种奇怪行，
 * 以及合并步骤因撞约束而跳过的行。
 *
 * 回填必须**撞不到唯一约束**：
 * 唯一索引可能已经存在（库开过一次），此时若目标标识已被别的行占用，
 * 直接 UPDATE 就会撞约束抛异常。所以先看目标值是否已被占用：
 * 已被占用的行不写（留给合并步骤处理）。
 *
 * @param {object} db DatabaseSync 句柄
 */
function backfillMigratedItem (db) {
  const rows = db.prepare(
    "SELECT id, user_id, game, detail, migrated_item FROM scores " +
    "WHERE (migrated_item IS NULL OR migrated_item = '') AND detail IS NOT NULL AND detail <> ''"
  ).all()
  if (!rows.length) return
  const update = db.prepare("UPDATE scores SET migrated_item = ? WHERE id = ?")
  const existing = db.prepare(
    "SELECT id FROM scores WHERE user_id = ? AND game = ? AND migrated_item = ? AND id <> ? " +
    "AND migrated_item IS NOT NULL AND migrated_item <> ''"
  )

  rows.forEach(function (row) {
    const itemKey = deriveMigratedItem(row)
    if (!itemKey) return
    // 目标标识已被别的行占用 → 不写（否则撞唯一约束）
    const hit = existing.get(Number(row.user_id || 0), row.game, itemKey, row.id)
    if (hit) return
    try {
      update.run(itemKey, row.id)
    } catch (e) {
      // 撞约束（索引已存在且刚被别的行占了）→ 跳过这一行，不影响其余行
    }
  })
}

/**
 * 建「迁移条目标识」唯一索引。
 *
 * 失败（库里还有没合并干净的重复行）只记警告并继续 ——
 * 没有唯一索引只是「可能重复」，总比整个游戏模块起不来强。
 *
 * @param {object} db DatabaseSync 句柄
 */
function createMigratedItemUniqueIndex (db) {
  // P3b：老库可能已有同名旧索引 (game, migrated_item)，IF NOT EXISTS 会静默跳过，
  // 而 upsert 的冲突目标是 (user_id, game, migrated_item) —— 不匹配就永久 500。
  // 定义不含 USER_ID 时先删旧索引再按新定义重建。
  try {
    const row = db.prepare(
      "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_scores_migrated_item'"
    ).get()
    if (row && String(row.sql || "").toUpperCase().indexOf("USER_ID") === -1) {
      db.exec("DROP INDEX idx_scores_migrated_item")
    }
  } catch (e) {}
  db.exec(
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_scores_migrated_item " +
    "ON scores(user_id, game, migrated_item) WHERE migrated_item IS NOT NULL AND migrated_item <> ''"
  )
}

/**
 * 查「迁移条目标识」唯一索引在不在。
 *
 * **为什么必须显式查、而不是靠建索引那次有没有抛异常**：
 * 建索引失败只有两种来源 ——
 * a) 库里还有没合并干净的重复行（CREATE UNIQUE INDEX 直接失败）；
 * b) 索引**已经存在**（CREATE UNIQUE INDEX IF NOT EXISTS 静默跳过，
 *    即使这次因为别的原因失败过，索引也可能是在的）。
 *
 * 两种情况都会「记一条警告」，光看警告分不出索引到底在不在。
 * 而 insertScore 的 upsert 分支硬依赖这个索引：
 * 索引不在 → SQLite 报 "ON CONFLICT clause does not match any
 * PRIMARY KEY or UNIQUE constraint" → 迁移成绩写不进去 →
 * 用户的老数据永远迁不走。所以必须直接查 sqlite_master。
 *
 * 查的时候**顺带确认这个索引能不能被 upsert 的冲突目标命中**：
 * 冲突目标带 WHERE 子句（部分索引），索引的定义也必须带，
 * 否则一样报 "ON CONFLICT clause does not match ..."。
 * 索引被外部重建成了别的定义时，这里会判成「不在」→ 走降级路径。
 *
 * @param {object} db DatabaseSync 句柄
 * @returns {boolean} 索引在不在（且能被 upsert 命中）
 */
function hasMigratedItemUniqueIndex (db) {
  try {
    const row = db.prepare(
      "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_scores_migrated_item'"
    ).get()
    if (!row) return false
    const sql = String(row.sql || "").toUpperCase()
    // 索引必须建在 migrated_item 上，且是部分索引（带 WHERE），
    // 否则 upsert 的冲突目标匹配不上 → 一样会抛。
    if (sql.indexOf("MIGRATED_ITEM") === -1) return false
    if (sql.indexOf("WHERE") === -1) return false
    if (sql.indexOf("USER_ID") === -1) return false   // 老索引 (game, migrated_item) 不匹配 upsert
    return true
  } catch (e) {
    // 查不了就当没有 → 走降级路径（宁可重复，不可迁移不了）
    return false
  }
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
  // PRAGMA 失败只影响性能/外键，不影响功能 —— 记警告继续，不让开库整体失败
  try { db.exec("PRAGMA journal_mode = WAL") } catch (e) { warnSchemaStep("设置 WAL 日志模式", e) }
  try { db.exec("PRAGMA foreign_keys = ON") } catch (e) { warnSchemaStep("开启外键约束", e) }
  // 建表失败必须抛：没有表的话每个接口都会 500，不如早点失败
  db.exec(SCHEMA)
  // P3b：用户隔离（老库补列 / 重建主键），必须在迁移去重之前 ——
  // 去重的唯一索引引用了 user_id，列得先存在。
  migrateUserColumns(db)
  // schema 迁移失败不许抛：历史数据再脏也不该让整个游戏模块起不来
  applyMigrationDedupSchema(db)
  // 唯一索引在不在 —— insertScore 的迁移写入分支靠它决定走 upsert 还是降级。
  // 索引不存在时 upsert 会直接抛（ON CONFLICT clause does not match any
  // PRIMARY KEY or UNIQUE constraint），那会让用户的老数据永远迁不走。
  //
  // 这是**每个库各自一份**的闭包变量（不是模块级变量）——
  // 一个库的索引状态不会串到另一个库上。
  // 运行期索引被外部删掉时，insertScore 的 upsert 分支会**重新探测一次**
  // 并把它改成 false（同样只改这一个库的）。
  let hasUniqueIndex = hasMigratedItemUniqueIndex(db)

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
     *
     * 迁移来的成绩（detail 带 migrated 标记与条目标识）走**幂等 upsert**：
     * 同一条老数据重复写入时不会产生第二条记录 —— 库里只有一条。
     * 正常游戏写入的成绩不受影响（每一局都是独立的一局，照旧裸 INSERT）。
     *
     * @param {object} rec
     * @returns {{id:number, score:number, rank:number, isBest:boolean, deduped:boolean}}
     */
    insertScore: function (rec) {
      const r = rec || {}
      const game = String(r.game || "")
      const uid = Number(r.user_id || 0)
      const score = Math.max(0, Math.round(Number(r.score) || 0))
      const now = Date.now()
      const detail = r.detail ? JSON.stringify(r.detail) : null
      const migratedItem = migrationItemKey(r.detail)
      let id = 0
      let deduped = false

      if (migratedItem) {
        // 迁移成绩：按 (game, 条目标识) 幂等 upsert。
        // 重复写同一条 → 更新那一行（分数取较大的那个，不让用户分数被旧值覆盖），
        // 而不是插出第二条（重复行会让排行榜出现重复成绩、局数翻倍）。
        //
        // 注意：冲突目标必须带上与唯一索引**完全一致**的 WHERE 条件 ——
        // 索引是部分索引（partial index），少了 WHERE 会报
        // "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint"。
        //
        // 先查一次是否已存在：既能拿到那一行的 id，
        // 也能判断这次到底是「插入」还是「命中已有行」。
        // （不能靠 lastInsertRowid 判断 —— upsert 走 DO UPDATE 时它返回的是
        //  上一次 INSERT 的 rowid，是个陈旧值。）
        const existing = db.prepare(
          "SELECT id FROM scores WHERE user_id = ? AND game = ? AND migrated_item = ?"
        ).get(uid, game, migratedItem)

        // 两条路径（upsert / 裸 INSERT）用的是同一组参数
        const params = [
          uid,
          game,
          score,
          r.level === undefined || r.level === null ? null : Number(r.level),
          Math.max(0, Math.round(Number(r.durationMs) || 0)),
          r.steps === undefined || r.steps === null ? null : Number(r.steps),
          r.hints === undefined || r.hints === null ? null : Number(r.hints),
          detail,
          now,
          migratedItem
        ]

        // 裸 INSERT 语句（降级路径用）
        const insertSql =
          "INSERT INTO scores (user_id, game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
          "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"

        /**
         * 降级路径：裸 INSERT。
         *
         * **唯一索引不在**时（正是「建索引失败」这条退化路径本身造成的结果），
         * ON CONFLICT 写法会被 SQLite 直接拒绝：
         * "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint"。
         * 若照抛，迁移成绩一条都写不进去 →
         * migrateFromLocalStorage 记 failed → 老键保留 → 每轮都重试、每轮都失败
         * → **用户的老数据永远迁不走**，而且每次迁移请求都 500。
         * 那比「可能有重复行」严重得多。
         *
         * 所以这里退化成**裸 INSERT**：
         * - 写进去是第一位（能迁走 > 不重复）；
         * - 代价是同一条老数据可能重复入库 → 排行榜出现重复成绩、plays 虚高。
         *
         * 重复能兜住多少：客户端每条成功写入都会打 meta 标记
         * （MIGRATION_FLAG + ".done:" + 条目标识），下一轮迁移读到标记就跳过。
         * 所以**同一条老数据在同一轮迁移里不会重复**（一条老记录只迁一次），
         * 重复只可能出现在「标记写失败」或「用户清过标记」的场合 ——
         * 兜得住大部分，但兜不住全部。
         *
         * 注意：这里不吞异常 —— 裸 INSERT 失败（磁盘满、库损坏）是**真错误**，
         * 必须照常抛给调用方，不能伪装成「写成功了」。
         *
         * 返回值语义：裸 INSERT **总是插新行**，
         * 所以 id 取 lastInsertRowid（刚插进去的那行），
         * deduped 置 false —— 「没有命中已有行」。
         *
         * @returns {{id:number, deduped:boolean}}
         */
        const degradedInsert = function () {
          const stmt = db.prepare(insertSql)
          const info = stmt.run.apply(stmt, params)
          return { id: Number(info.lastInsertRowid), deduped: false }
        }

        if (hasUniqueIndex) {
          try {
            const stmt = db.prepare(
              "INSERT INTO scores (user_id, game, score, level, duration_ms, steps, hints, detail, played_at, migrated_item) " +
              "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) " +
              "ON CONFLICT(user_id, game, migrated_item) WHERE migrated_item IS NOT NULL AND migrated_item <> '' " +
              "DO UPDATE SET " +
              "score = MAX(scores.score, excluded.score), " +
              "level = COALESCE(excluded.level, scores.level), " +
              "duration_ms = excluded.duration_ms, " +
              "steps = COALESCE(excluded.steps, scores.steps), " +
              "hints = COALESCE(excluded.hints, scores.hints), " +
              "detail = excluded.detail, " +
              "played_at = MIN(scores.played_at, excluded.played_at)"
            )
            stmt.run.apply(stmt, params)
            deduped = !!existing
            if (existing) {
              id = Number(existing.id)
            } else {
              const row = db.prepare(
                "SELECT id FROM scores WHERE user_id = ? AND game = ? AND migrated_item = ?"
              ).get(uid, game, migratedItem)
              id = row ? Number(row.id) : 0
            }
          } catch (e) {
            // **索引在开库之后被外部删掉**（外部工具、旧版代码、手工修库、
            // 甚至别的进程）→ upsert 必然抛 "ON CONFLICT clause does not match
            // any PRIMARY KEY or UNIQUE constraint"。
            //
            // 若照抛，症状与「索引从一开始就没建起来」**完全一样**：
            // 接口 500 → 迁移每轮都失败 → 用户的老数据永远迁不走。
            // 而 `hasUniqueIndex` 只是 openDb 那一刻的**一次性快照**，
            // 不会自动跟着库里的实际状态更新 —— 所以这里必须**重新探测一次**。
            //
            // 判定顺序很重要：**先探测，再决定**。
            // - 索引确实不在了 → 转裸 INSERT（写进去），并把这个库的
            //   hasUniqueIndex 改成 false（后续写入不再白撞一次）。
            // - 索引还在 → 说明是**别的错误**（磁盘满、库损坏、字段约束…）
            //   → **照抛**，不能把真错误伪装成「写成功了」。
            //
            // 不靠异常文本匹配：SQLite 换个版本改个措辞就会漏判，
            // 而且文本匹配会把「索引不在」和「别的错误」混为一谈。
            if (hasMigratedItemUniqueIndex(db)) throw e
            hasUniqueIndex = false
            const out = degradedInsert()
            id = out.id
            deduped = out.deduped
          }
        } else {
          const out = degradedInsert()
          id = out.id
          deduped = out.deduped
        }
      } else {
        const info = db.prepare(
          "INSERT INTO scores (user_id, game, score, level, duration_ms, steps, hints, detail, played_at) " +
          "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        ).run(
          uid,
          game,
          score,
          r.level === undefined || r.level === null ? null : Number(r.level),
          Math.max(0, Math.round(Number(r.durationMs) || 0)),
          r.steps === undefined || r.steps === null ? null : Number(r.steps),
          r.hints === undefined || r.hints === null ? null : Number(r.hints),
          detail,
          now
        )
        id = Number(info.lastInsertRowid)
      }

      const bestRow = db.prepare("SELECT MAX(score) AS best FROM scores WHERE user_id = ? AND game = ?").get(uid, game)
      const best = bestRow && bestRow.best !== null ? Number(bestRow.best) : 0
      const better = db.prepare(
        "SELECT COUNT(*) AS n FROM scores WHERE user_id = ? AND game = ? AND score > ?"
      ).get(uid, game, score)
      const rank = (better ? Number(better.n) : 0) + 1

      return { id: id, score: score, rank: rank, isBest: score >= best, deduped: deduped }
    },

    /**
     * 排行榜：按分数倒序。
     * @param {string} game
     * @param {number} [limit]
     * @returns {Array<object>}
     */
    getScores: function (game, limit, userId) {
      const lim = Math.max(1, Math.min(500, Number(limit) || 20))
      const uid = Number(userId || 0)
      const rows = db.prepare(
        "SELECT * FROM scores WHERE user_id = ? AND game = ? ORDER BY score DESC, played_at ASC LIMIT ?"
      ).all(uid, String(game), lim)
      return rows.map(toScore)
    },

    /**
     * 个人统计。
     * @param {string} game
     * @returns {{game:string, best:number, plays:number, avg:number, rank:number}}
     */
    getStats: function (game, userId) {
      const g = String(game)
      const uid = Number(userId || 0)
      const row = db.prepare(
        "SELECT MAX(score) AS best, COUNT(*) AS plays, AVG(score) AS avg FROM scores WHERE user_id = ? AND game = ?"
      ).get(uid, g)
      const best = row && row.best !== null ? Number(row.best) : 0
      const plays = row ? Number(row.plays) : 0
      const avg = row && row.avg !== null ? Math.round(Number(row.avg)) : 0
      const better = db.prepare(
        "SELECT COUNT(*) AS n FROM scores WHERE user_id = ? AND game = ? AND score > ?"
      ).get(uid, g, best)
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
      const uid = Number(o.userId || 0)
      const lim = Math.max(1, Math.min(1000, Number(o.limit) || 100))
      const where = ["user_id = ?"]
      const params = [uid]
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
    getProgress: function (game, userId) {
      const uid = Number(userId || 0)
      const rows = db.prepare("SELECT key, value FROM progress WHERE user_id = ? AND game = ?").all(uid, String(game))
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
    setProgress: function (game, key, value, userId) {
      const uid = Number(userId || 0)
      db.prepare(
        "INSERT INTO progress (user_id, game, key, value, updated_at) VALUES (?, ?, ?, ?, ?) " +
        "ON CONFLICT(user_id, game, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
      ).run(uid, String(game), String(key), JSON.stringify(value), Date.now())
      return true
    },

    /**
     * 读已解锁成就。
     * @returns {Array<{id:string, unlockedAt:number}>}
     */
    getAchievements: function (userId) {
      const uid = Number(userId || 0)
      return db.prepare("SELECT id, unlocked_at FROM achievements WHERE user_id = ? ORDER BY unlocked_at ASC")
        .all(uid)
        .map(function (r) { return { id: r.id, unlockedAt: Number(r.unlocked_at) } })
    },

    /**
     * 解锁成就（已解锁则返回 false）。
     * @param {string} id
     * @returns {boolean} 本次是否新解锁
     */
    unlockAchievement: function (id, userId) {
      const key = String(id)
      const uid = Number(userId || 0)
      const exists = db.prepare("SELECT id FROM achievements WHERE user_id = ? AND id = ?").get(uid, key)
      if (exists) return false
      db.prepare("INSERT INTO achievements (user_id, id, unlocked_at) VALUES (?, ?, ?)").run(uid, key, Date.now())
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
    getOverview: function (userId) {
      const uid = Number(userId || 0)
      const rows = db.prepare(
        "SELECT game, MAX(score) AS best, COUNT(*) AS plays, AVG(score) AS avg FROM scores WHERE user_id = ? GROUP BY game"
      ).all(uid)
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

    /**
     * 清空成绩。
     *
     * 给「清空全部进度」用 —— 改造后首页读的是数据库，
     * 只清 localStorage 会让本地与数据库永久不一致。
     *
     * @param {string} [game] 只清这一个游戏；不传则清全部
     * @returns {number} 删掉多少行
     */
    clearScores: function (game, userId) {
      const uid = Number(userId || 0)
      if (game === undefined || game === null || String(game).trim() === "") {
        const r = db.prepare("DELETE FROM scores WHERE user_id = ?").run(uid)
        return Number(r.changes) || 0
      }
      const r = db.prepare("DELETE FROM scores WHERE user_id = ? AND game = ?").run(uid, String(game))
      return Number(r.changes) || 0
    },

    /**
     * 清空关卡进度。
     *
     * @param {string} [game] 只清这一个游戏；不传则清全部
     * @returns {number} 删掉多少行
     */
    clearProgress: function (game, userId) {
      const uid = Number(userId || 0)
      if (game === undefined || game === null || String(game).trim() === "") {
        const r = db.prepare("DELETE FROM progress WHERE user_id = ?").run(uid)
        return Number(r.changes) || 0
      }
      const r = db.prepare("DELETE FROM progress WHERE user_id = ? AND game = ?").run(uid, String(game))
      return Number(r.changes) || 0
    },

    /**
     * 清空成就解锁记录。
     *
     * @returns {number} 删掉多少行
     */
    clearAchievements: function (userId) {
      const uid = Number(userId || 0)
      const r = db.prepare("DELETE FROM achievements WHERE user_id = ?").run(uid)
      return Number(r.changes) || 0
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
    sendJson(res, 200, { ok: true, scores: getDb().getScores(game, limit, req.userId || 0) })
  })

  router.add("GET", "/api/games/scores/stats", function (req, res, params, query) {
    const game = String(query.get("game") || "")
    if (!game) { sendJson(res, 400, { ok: false, error: "缺少 game 参数" }); return }
    sendJson(res, 200, { ok: true, stats: getDb().getStats(game, req.userId || 0) })
  })

  router.add("GET", "/api/games/history", function (req, res, params, query) {
    const opts = {
      game: query.get("game") || undefined,
      from: query.get("from") ? Number(query.get("from")) : undefined,
      to: query.get("to") ? Number(query.get("to")) : undefined,
      limit: query.get("limit") ? Number(query.get("limit")) : undefined,
      userId: req.userId || 0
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
        detail: body.detail,
        user_id: req.userId || 0
      }
      const r = getDb().insertScore(rec)
      sendJson(res, 200, {
        ok: true, id: r.id, rank: r.rank, isBest: r.isBest, score: r.score, deduped: !!r.deduped
      })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "写入成绩失败" })
    })
  })

  router.add("GET", "/api/games/progress", function (req, res, params, query) {
    const game = String(query.get("game") || "")
    if (!game) { sendJson(res, 400, { ok: false, error: "缺少 game 参数" }); return }
    sendJson(res, 200, { ok: true, progress: getDb().getProgress(game, req.userId || 0) })
  })

  router.add("POST", "/api/games/progress", function (req, res) {
    readJsonBody(req).then(function (body) {
      const game = needGame(body)
      const key = String(body.key || "").trim()
      if (!key) throw new HttpError(400, "缺少 key 字段")
      getDb().setProgress(game, key, body.value === undefined ? null : body.value, req.userId || 0)
      sendJson(res, 200, { ok: true })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "写入进度失败" })
    })
  })

  router.add("GET", "/api/games/achievements", function (req, res) {
    sendJson(res, 200, { ok: true, achievements: getDb().getAchievements(req.userId || 0) })
  })

  router.add("POST", "/api/games/achievements", function (req, res) {
    readJsonBody(req).then(function (body) {
      const id = String(body.id || "").trim()
      if (!id) throw new HttpError(400, "缺少 id 字段")
      sendJson(res, 200, { ok: true, unlocked: getDb().unlockAchievement(id, req.userId || 0) })
    }).catch(function (err) {
      if (err instanceof HttpError) { sendJson(res, err.status, { ok: false, error: err.message }); return }
      sendJson(res, 500, { ok: false, error: "解锁成就失败" })
    })
  })

  router.add("GET", "/api/games/overview", function (req, res) {
    sendJson(res, 200, { ok: true, overview: getDb().getOverview(req.userId || 0) })
  })

  // 清空接口：给「清空全部进度」用。
  //
  // 改造后首页读的是数据库，只清 localStorage 会让两边永久不一致
  // （用户点了清空，首页还显示旧最高分与旧局数）。
  // 这个接口把成绩 / 关卡进度 / 成就解锁记录一起清掉。
  //
  // 带 game 参数时只清那个游戏；不带就全清。
  router.add("DELETE", "/api/games/scores", function (req, res, params, query) {
    const game = String(query.get("game") || "").trim()
    try {
      const db = getDb()
      const scores = db.clearScores(game || undefined, req.userId || 0)
      const progress = db.clearProgress(game || undefined, req.userId || 0)
      // 成就按用户隔离；带 game 时不清成就
      const achievements = game ? 0 : db.clearAchievements(req.userId || 0)
      sendJson(res, 200, {
        ok: true,
        scores: scores,
        progress: progress,
        achievements: achievements
      })
    } catch (err) {
      sendJson(res, 500, { ok: false, error: "清空成绩失败" })
    }
  })

  // meta 接口：给迁移做幂等标记用（标记本身也在库里，读写都走同一个库）
  router.add("GET", "/api/games/meta", function (req, res, params, query) {
    const uid = Number(req.userId || 0)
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
      sendJson(res, 200, { ok: true, value: getDb().getMeta(key + "@u" + uid) })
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
      getDb().setMeta(key + "@u" + Number(req.userId || 0), value)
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
