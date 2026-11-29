"use strict"
/**
 * api.js —— 游戏接口的浏览器侧封装
 *
 * 页面只认这一层，不直接写 fetch。
 * 所有函数在接口返回体不含 ok:true 时 reject，错误信息在 err.message 里。
 *
 * 说明：GET 类接口出 500 时返回体是 {error:"服务端出错"}（没有 ok 字段），
 * 因此判断成功的条件是 data.ok === true，而不是 data.ok !== false。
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
      if (!data || data.ok !== true) {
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
