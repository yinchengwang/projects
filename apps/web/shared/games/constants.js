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

module.exports = {
  MIGRATION_FLAG: MIGRATION_FLAG,
  MIGRATION_DONE_PREFIX: MIGRATION_DONE_PREFIX,
  MIGRATION_VERSION: MIGRATION_VERSION,
  META_KEY_ALLOW_LIST: META_KEY_ALLOW_LIST,
  META_VALUE_MAX_LENGTH: META_VALUE_MAX_LENGTH,
  isAllowedMetaKey: isAllowedMetaKey
}
