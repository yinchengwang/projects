"use strict"
/**
 * games/leaderboard/core.js —— 排行榜逻辑核（零 DOM）
 *
 * 简报说用 shared/games/api.js 的 getLeaderboard —— 真实 api.js 根本没有这个函数。
 * 真实导出是 getScores(game,limit) / getStats(game) / getHistory / saveScore ...
 * 本核只认真实存在的 getScores + getStats（core 注入 api，测试注入 fake）。
 * 排名并列/跳号逻辑照搬源页面 leaderboard.js 的 rankOf：
 * 名次 = 分数严格高于本行的人数 + 1，[300,300,100] → [1,1,3]。
 */

/**
 * @param {{api?: object, seed?: Array<object>, game?: string}} opts
 * @returns {{view: Function, refresh: Function, pick: Function}}
 */
function create (opts) {
  const options = opts || {}
  const api = options.api
  const state = {
    game: options.game || "snake",
    rows: Array.isArray(options.seed) ? options.seed.slice() : [],
    stats: {},
    loading: false,
    error: ""
  }
  if (!api && !options.seed) throw new Error("leaderboard 核心需要注入 api 或 seed")

  /** 第 i 行名次：同分并列同号，下一档跳号 */
  function rankOf (rows, i) {
    const self = Number(rows[i] && rows[i].score) || 0
    let above = 0
    for (let k = 0; k < rows.length; k++) {
      if (k === i) continue
      if ((Number(rows[k] && rows[k].score) || 0) > self) above++
    }
    return above + 1
  }

  function view () {
    return {
      title: "排行榜",
      game: state.game,
      rows: state.rows.map(function (r, i) {
        return {
          game: r.game, user: r.user,
          score: Number(r.score) || 0,
          rank: rankOf(state.rows, i),
          playedAt: r.playedAt
        }
      }),
      stats: Object.assign({}, state.stats),
      loading: state.loading,
      error: state.error
    }
  }

  function refresh (game) {
    const target = game || state.game
    state.game = target
    if (!api || typeof api.getScores !== "function") return Promise.resolve(view())
    state.loading = true
    state.error = ""
    return Promise.all([
      Promise.resolve(api.getScores(target, 20)),
      Promise.resolve(api.getStats ? api.getStats(target) : {})
    ]).then(function (res) {
      state.rows = Array.isArray(res[0]) ? res[0].slice() : []
      state.stats = res[1] || {}
      state.loading = false
      return view()
    }).catch(function (err) {
      state.loading = false
      state.error = (err && err.message) || "未知错误"
      // 读表失败不打断页面：保留上一版榜单
      return view()
    })
  }

  function pick (game) {
    state.rows = []
    state.stats = {}
    return refresh(game)
  }

  return { view: view, refresh: refresh, pick: pick }
}

module.exports = { create: create }
