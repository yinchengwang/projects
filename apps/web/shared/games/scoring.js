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
