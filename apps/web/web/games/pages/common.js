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

/**
 * 各游戏对 level 字段的解读。
 *
 * level 的语义统一为「关卡 / 难度编号」，但每个游戏编号的含义不同，
 * 所以文案也必须按游戏取 —— 统一写「等级」会同时出两种错：
 * 贪吃蛇 / 2048 恒为 1，榜上每行都挂一句「等级 1」（纯噪音）；
 * 数独的 level 是难度索引（0 简单 / 1 中等 / 2 困难），
 * 写成「等级 1.5」是误导（那不是等级，是难度倍率）。
 *
 * - snake / game2048：level 无意义（恒为 1），整句不显示
 * - sudoku：level 是难度索引 0 简单 / 1 中等 / 2 困难
 * - match3：level 是关卡号
 */
const LEVEL_LABELS = {
  sudoku: { label: "难度", values: ["简单", "中等", "困难"] },
  match3: { label: "第", suffix: "关" }
}

/**
 * 数独 level 的歧义值。
 *
 * 数独的 level 列在开发窗口里换过一次语义：
 * 旧语义写难度系数（简单 1 / 中等 1.5 / 困难 2），
 * 新语义写难度索引（0 简单 / 1 中等 / 2 困难）。
 *
 * 只有 1 在两种语义下都合法 —— 而含义相反：
 * 新语义下 1 是「中等」，旧语义下 1 是「简单」。
 * 同一个值两种含义，**无法区分**：
 * 新记录才带 detail.difficultyFactor（难度系数），
 * 但老记录根本没有这个字段，也没有别的字段能反推系数
 * （detail.difficulty 只在 detail 整体存在时才有意义，老行常常整个 detail 都没有），
 * 所以只能一刀切：一律不显示。
 *
 * 0 只可能来自新语义（旧语义没有 0），2 两种语义都是「困难」——
 * 这两个值可以放心显示。
 */
const SUDOKU_AMBIGUOUS_LEVEL = 1

/**
 * 把一条成绩的 level 渲染成一句人能看懂的话。
 *
 * 渲染不出来时返回空串 —— 调用方直接拼在文案后面，
 * 空串就等于这句话不存在，不会留下「· 」这种半截标点。
 *
 * 数独的难度文案（detail.difficultyFactor）只在这里做审计留痕，
 * 页面不消费它 —— 真实难度无法从 level 列反推（见 SUDOKU_AMBIGUOUS_LEVEL）。
 *
 * @param {object} s 一条成绩（要有 game 与 level）
 * @returns {string} 形如「 · 难度 中等」「 · 第 3 关」
 */
function levelSuffix (s) {
  if (!s) return ""
  const level = s.level
  if (level === undefined || level === null) return ""
  const conf = LEVEL_LABELS[s.game]
  if (!conf) return ""
  if (conf.values) {
    // 歧义值（新旧两种语义含义相反）：不显示，
    // 宁可少显示也不要显示错 —— 「难度 中等」写在老简单局上就是错文案
    if (Number(level) === SUDOKU_AMBIGUOUS_LEVEL) return ""
    const name = conf.values[Number(level)]
    // 难度索引越界（老数据里存过系数 1 / 1.5 / 2）时不硬编一个名字
    if (!name) return ""
    return " · " + conf.label + " " + name
  }
  return " · " + conf.label + " " + level + " " + (conf.suffix || "")
}

/**
 * 一行成绩后面的补充说明（关卡 / 难度 + 通关情况）。
 *
 * 历史页与排行榜页原本各写了一份字面相同的 metaSuffix ——
 * 两份拷贝迟早各自走样（这已经是「顺序不一致」问题的第 2 次发生），
 * 所以收敛到这一份，两页共用同一个函数、同一种排列。
 *
 * 顺序固定为：**关卡 / 难度在前，通关情况在后**。
 * 用户横跳两页看到的应是同一句话的同一种排列。
 *
 * - 三消的失败局分数照写（不打折），靠 detail.won 区分 ——
 *   榜上标一句「未通关」，用户就不会问「我明明打了 3000 分怎么旁边那局 3000 分是通关的」。
 * - detail.won === false → 「 · 未通关」
 * - detail.won === true 且有 stars → 「 · N 星」
 *
 * @param {object} s 一条成绩
 * @returns {string} 形如「 · 第 3 关 · 未通关」
 */
function metaSuffix (s) {
  let out = levelSuffix(s)
  const detail = (s && s.detail) || {}
  if (detail.won === false) out += " · 未通关"
  else if (detail.won === true && detail.stars) out += " · " + detail.stars + " 星"
  return out
}

/**
 * 读数据库里的最高分。
 *
 * ---------------------------------------------------------------
 * 为什么最高分必须读数据库
 * ---------------------------------------------------------------
 * 老数据（最高分）原来只存在 localStorage 的 games_ 前缀键里，
 * 迁移到数据库后**老键会被删掉**。
 * 如果游戏页还从 localStorage 读最高分，就会出现：
 *   首页显示 320 分（读数据库）、排行榜有 320 分（读数据库）、
 *   游戏页显示 0 分（读本地，老键已被删）——
 *   用户会以为成绩丢了。这是「排行榜是我的核心诉求」直接命中的问题。
 *
 * 所以：**数据库是唯一真相**，localStorage 只作离线兜底
 *（接口挂了、服务没起来时至少还能显示个本地值）。
 *
 * @param {object} api shared/games/api.js
 * @param {string} game 游戏 key
 * @param {number} fallback 接口不可用时的兜底值（一般是本地最高分）
 * @returns {Promise<number>} 最高分
 */
function fetchBestScore (api, game, fallback) {
  const fb = function () {
    const n = Number(fallback)
    return isFinite(n) && n > 0 ? n : 0
  }
  if (!api || typeof api.getStats !== "function") {
    return Promise.resolve(fb())
  }
  return Promise.resolve()
    .then(function () { return api.getStats(game) })
    .then(function (stats) {
      const best = Number(stats && stats.best)
      // stats.best 缺失或非法 → 用兜底值
      if (!isFinite(best)) return fb()
      return best
    })
    .catch(function () {
      // 接口失败不打断游戏 —— 退回本地兜底
      return fb()
    })
}

module.exports = {
  GAMES: GAMES,
  formatTime: formatTime,
  formatDuration: formatDuration,
  gameLabel: gameLabel,
  levelSuffix: levelSuffix,
  metaSuffix: metaSuffix,
  fetchBestScore: fetchBestScore
}
