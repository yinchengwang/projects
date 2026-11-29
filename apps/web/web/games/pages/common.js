"use strict"
/**
 * common.js —— 排行榜页与历史记录页共用的小工具
 *
 * 这两个页面对「游戏清单」「时间格式」的需求完全一样，
 * 放一份在这里，两个页面各自 require，避免两处各写一遍后走样。
 */

/** 可选的游戏（与游戏中心的入口一致） */
const GAMES = [
  { key: "snake", label: "贪吃蛇" },
  { key: "game2048", label: "2048" },
  { key: "sudoku", label: "数独" },
  { key: "match3", label: "消消乐" }
]

/**
 * 补零。
 * @param {number} n
 * @returns {string}
 */
function pad (n) {
  return n < 10 ? "0" + n : String(n)
}

/**
 * 时间戳转可读串。
 *
 * playedAt 缺失或非法时返回空串 —— 不返回 "Invalid Date"，
 * 否则后面的 getMonth() 会变成 NaN，界面上出现 "NaN-NaN NaN:NaN"。
 * @param {number} ts
 * @returns {string}
 */
function formatTime (ts) {
  if (!ts) return ""
  const d = new Date(ts)
  if (isNaN(d.getTime())) return ""
  return (d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes())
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
  if (h > 0) return h + ":" + pad(m) + ":" + pad(s)
  return m + ":" + pad(s)
}

/**
 * 游戏 key → 中文标签。
 * @param {string} key
 * @returns {string}
 */
function gameLabel (key) {
  const hit = GAMES.filter(function (g) { return g.key === key })[0]
  return hit ? hit.label : String(key || "")
}

module.exports = {
  GAMES: GAMES,
  formatTime: formatTime,
  formatDuration: formatDuration,
  gameLabel: gameLabel
}
