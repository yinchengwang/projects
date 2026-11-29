"use strict"
/**
 * constants.js —— 游戏模块共享常量（单一真相）
 *
 * 纯 JS、无任何依赖，浏览器与 Node 都能直接 require。
 * server/ → shared/ 的引用是安全的（这里不含 node:sqlite 等服务端专用代码），
 * 反过来 shared/ → server/ 才不安全（会把服务端代码打进浏览器包）。
 * 本文件就是为此设计的。
 *
 * 迁移标记原本在 shared/games/migrate.js 与 server/games-db.js 各写一份，
 * 靠注释保持一致 —— 改一边另一边不会跟着变，只会让 flag 检查静默失配
 * （要么重复迁导致分数翻倍，要么永远不迁）。所以统一放这里。
 */

/** 迁移标记：老 localStorage 数据是否已导入过 */
const MIGRATION_FLAG = "migrated_from_localstorage"

/** 已迁条目清单的 meta 键前缀 —— 必须是 MIGRATION_FLAG + ".done:" */
const MIGRATION_DONE_PREFIX = MIGRATION_FLAG + ".done:"

/** 迁移标记的版本号 —— 迁移规则变了就换版本号，让标记失效重迁 */
const MIGRATION_VERSION = "v1"

/**
 * 迁移来源标记 —— 写进成绩的 detail 里，表示「这条是从老 localStorage 迁来的」。
 *
 * 服务端靠它区分「迁移来的成绩」与「正常游戏写入的成绩」：
 * 只有迁移来的成绩才参与去重，正常写入的每一局都是独立的一局，不能去重。
 */
const MIGRATED_FROM = "localStorage"

/**
 * 迁移条目标识在 detail 里的字段名。
 *
 * 服务端按 (game, 这个标识) 做唯一约束，实现「同一条老数据只入一次库」。
 */
const MIGRATION_ITEM_KEY = "itemKey"

/** 迁移条目标识的最大长度（字符数）—— 防止超长标识把库撑爆 */
const MIGRATION_ITEM_KEY_MAX_LENGTH = 200

/**
 * meta 接口允许写的键名。
 *
 * 只放行迁移标记本身和它的「已迁条目」前缀 ——
 * 其它键一律拒绝，避免随手一个 POST 就把整体迁移标记永久关掉。
 */
const META_KEY_ALLOW_LIST = [MIGRATION_FLAG]

/** meta 值的长度上限（字符数） */
const META_VALUE_MAX_LENGTH = 256

/**
 * 判断一个 meta 键名是否在白名单内。
 *
 * 规则：
 * - 整体迁移标记本身：放行
 * - 以 MIGRATION_DONE_PREFIX 开头且后面还有条目标识：放行
 * - 其它：拒绝
 *
 * @param {string} key
 * @returns {boolean}
 */
function isAllowedMetaKey (key) {
  const k = String(key || "")
  if (META_KEY_ALLOW_LIST.indexOf(k) !== -1) return true
  if (k.indexOf(MIGRATION_DONE_PREFIX) !== 0) return false
  // 前缀后面必须还有条目标识，空的（只有前缀）不算
  return k.length > MIGRATION_DONE_PREFIX.length
}

/**
 * 最高分条目标识的前缀 —— 形如 score:snake。
 *
 * 老版本的迁移只写得出「某游戏的最高分」这一类成绩，
 * 所以老行（detail 里有迁移标记但没有 itemKey）可以按这个前缀反推标识。
 */
const MIGRATION_SCORE_ITEM_PREFIX = "score:"

/**
 * 按游戏名拼出最高分的条目标识。
 *
 * @param {string} game 游戏名
 * @returns {string} 形如 score:snake
 */
function scoreMigrationItemKey (game) {
  return MIGRATION_SCORE_ITEM_PREFIX + String(game || "")
}

/**
 * 判断一个条目标识是否可以拿去当服务端去重的键。
 *
 * 规则：
 * - 非空字符串
 * - 长度不超过 MIGRATION_ITEM_KEY_MAX_LENGTH
 * - 只允许字母数字与 `-` `_` `:` `.` —— 这些字符足够表达
 *   「游戏名 + 条目类型 + 稳定特征」，且不会引入 SQL 通配语义
 *
 * @param {string} itemKey
 * @returns {boolean}
 */
function isValidMigrationItemKey (itemKey) {
  const k = String(itemKey || "")
  if (!k) return false
  if (k.length > MIGRATION_ITEM_KEY_MAX_LENGTH) return false
  return /^[A-Za-z0-9._:-]+$/.test(k)
}

module.exports = {
  MIGRATION_FLAG: MIGRATION_FLAG,
  MIGRATION_DONE_PREFIX: MIGRATION_DONE_PREFIX,
  MIGRATION_VERSION: MIGRATION_VERSION,
  MIGRATED_FROM: MIGRATED_FROM,
  MIGRATION_ITEM_KEY: MIGRATION_ITEM_KEY,
  MIGRATION_ITEM_KEY_MAX_LENGTH: MIGRATION_ITEM_KEY_MAX_LENGTH,
  MIGRATION_SCORE_ITEM_PREFIX: MIGRATION_SCORE_ITEM_PREFIX,
  META_KEY_ALLOW_LIST: META_KEY_ALLOW_LIST,
  META_VALUE_MAX_LENGTH: META_VALUE_MAX_LENGTH,
  isAllowedMetaKey: isAllowedMetaKey,
  isValidMigrationItemKey: isValidMigrationItemKey,
  scoreMigrationItemKey: scoreMigrationItemKey
}
