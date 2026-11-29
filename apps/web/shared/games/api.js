"use strict"
/**
 * api.js —— 游戏接口的浏览器侧封装
 *
 * 页面只认这一层，不直接写 fetch。
 * 所有函数在接口返回体不含 ok:true 时 reject，错误信息在 err.message 里。
 *
 * 说明：两层闸门。
 * 第一层看 HTTP 状态码（非 2xx 直接失败），第二层看返回体的 ok 字段。
 * 状态码是第一道闸，不依赖服务端返回体的一致性；
 * ok 字段是第二道闸，兼容「200 但业务失败」的返回体。
 */

/**
 * 把响应解析成 JSON，并把失败翻译成可读的错误。
 * @param {Response} res
 * @returns {Promise<object>} 解析后的 JSON
 */
function parse (res) {
  // 只有提供了数字状态码才做状态码判定；0 不是合法 HTTP 状态码，NaN 也不是
  const hasStatus = typeof res.status === "number"
  return res.json().then(function (data) {
    // 状态码是第一道闸：非 2xx 一律失败，错误信息优先取返回体里的 error
    if (hasStatus && !(res.status >= 200 && res.status < 300)) {
      throw new Error((data && data.error) || ("接口返回失败（HTTP " + res.status + "）"))
    }
    // 第二道闸：返回体必须自带 ok:true
    if (!data || data.ok !== true) {
      throw new Error((data && data.error) || "接口返回失败")
    }
    return data
  }, function (reason) {
    // 只有 JSON 语法错误才说明「服务端返回的不是 JSON」；
    // AbortError（请求被取消/超时）等其它错误原样抛出，避免误导用户
    if (reason && reason.name === "SyntaxError") {
      throw new Error("接口返回非 JSON（HTTP " + (hasStatus ? res.status : "未知") + "）")
    }
    throw reason
  })
}

/**
 * 发一个请求。
 * @param {string} url
 * @param {object} [opts] fetch 的第二参数
 * @returns {Promise<object>} 解析后的 JSON
 */
function request (url, opts) {
  return fetch(url, opts || {}).then(parse)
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

/**
 * 发一个 DELETE。
 * @param {string} url
 * @returns {Promise<object>}
 */
function del (url) {
  return request(url, { method: "DELETE" })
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
   *
   * detail 里带迁移标记与条目标识的成绩，服务端会做幂等去重
   * （同一条老数据重复写入不会产生第二条记录）。
   *
   * @param {object} rec
   * @returns {Promise<{id:number, rank:number, isBest:boolean, score:number, deduped:boolean}>}
   */
  saveScore: function (rec) {
    return post("/api/games/scores", rec).then(function (d) {
      return {
        id: d.id,
        rank: d.rank,
        isBest: d.isBest,
        score: d.score,
        deduped: !!d.deduped
      }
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
  },

  /**
   * 读一个 meta 值（迁移标记之类）。
   * 没有这个键时返回 null。
   * @param {string} key
   * @returns {Promise<string|null>}
   */
  getMeta: function (key) {
    return request("/api/games/meta?key=" + encodeURIComponent(key))
      .then(function (d) { return d.value === undefined || d.value === null ? null : String(d.value) })
  },

  /**
   * 写一个 meta 值。
   * @param {string} key
   * @param {string} value
   * @returns {Promise<boolean>}
   */
  setMeta: function (key, value) {
    return post("/api/games/meta", { key: key, value: String(value) })
      .then(function () { return true })
  },

  /**
   * 清空成绩（以及关卡进度、成就解锁记录）。
   *
   * 改造后首页读的是数据库，只清 localStorage 会让两边永久不一致，
   * 所以「清空全部进度」必须同时清数据库。
   *
   * @param {string} [game] 只清这一个游戏；不传则全清
   * @returns {Promise<{scores:number, progress:number, achievements:number}>}
   */
  clearAll: function (game) {
    const q = game ? "?game=" + encodeURIComponent(game) : ""
    return del("/api/games/scores" + q).then(function (d) {
      return {
        scores: Number(d.scores) || 0,
        progress: Number(d.progress) || 0,
        achievements: Number(d.achievements) || 0
      }
    })
  }
}

module.exports = api
