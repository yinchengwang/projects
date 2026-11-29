"use strict"
/**
 * leaderboard —— 排行榜
 *
 * 每个游戏一张榜，显示前 20 名 + 自己的统计（最高分、名次、局数、平均分）。
 * 数据来自 /api/games/scores 与 /api/games/scores/stats。
 */

const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")
const common = require("./common.js")

const PAGE = {
  data: {
    title: "排行榜",
    game: "snake",
    games: common.GAMES,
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
      const rank = rankOf(state.scores, i)
      return ui.el("div", { class: "game-rank-row" + (rank === 1 ? " is-top" : "") }, [
        ui.el("span", { class: "game-rank-no", text: String(rank) }),
        ui.el("span", { class: "game-rank-score", text: String(s.score) }),
        ui.el("span", { class: "game-rank-meta", text: common.formatTime(s.playedAt) + metaSuffix(s) })
      ])
    })

    const stats = state.stats || {}
    // 「我的名次」用服务端的 stats.rank：它的口径是「比我最高分还高的条数 + 1」，
    // 正是并列共名的竞赛名次，与上面榜单按分数算出的名次一致（同一个口径）。
    // 榜单只显示前 20 名，服务端这个数则算的是整张表，所以名次来源不同、含义相同。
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
        children: [state.loading && !rows.length
          ? ui.empty("读表中…", "马上就好")
          : (rows.length
            ? ui.el("div", { class: "game-rank-list" }, rows)
            : ui.empty("还没有成绩", "去玩一局，这里就有记录了"))]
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
 * 算第 i 行的名次（并列同名次）。
 *
 * 服务端 getScores 不返回 rank 字段（toScore 里没有），
 * 所以名次只能由前端按分数算。
 * 口径：名次 = 分数严格高于本行的人数 + 1 —— 同分并列同号，下一档跳号。
 * 例：[300, 300, 200] → [1, 1, 3]。
 * 这个口径与服务端 getStats.rank（严格高于我的条数 + 1）一致，
 * 所以榜单名次与页脚「我的名次」是同一把尺子。
 *
 * @param {Array<object>} scores 已按分数倒序排列的榜单
 * @param {number} i 当前行的下标
 * @returns {number}
 */
function rankOf (scores, i) {
  const self = Number(scores[i] && scores[i].score) || 0
  let above = 0
  for (let k = 0; k < scores.length; k++) {
    if (k === i) continue
    if ((Number(scores[k] && scores[k].score) || 0) > self) above++
  }
  return above + 1
}

/**
 * 榜单行后面的补充说明。
 *
 * 三消的失败局分数照写（不打折），靠 detail.won 区分 ——
 * 榜上标一句「未通关」，用户就不会问「我明明打了 3000 分怎么旁边那局 3000 分是通关的」。
 *
 * level 的文案按游戏取（common.levelSuffix）：
 * 贪吃蛇 / 2048 的 level 恒为 1，不显示；
 * 数独显示「难度 中等」而不是「等级 1.5」；
 * 三消显示「第 3 关」。
 *
 * @param {object} s 一条成绩
 * @returns {string}
 */
function metaSuffix (s) {
  let out = common.levelSuffix(s)
  const detail = s.detail || {}
  if (detail.won === false) out += " · 未通关"
  else if (detail.won === true && detail.stars) out += " · " + detail.stars + " 星"
  return out
}

if (typeof global !== "undefined" && typeof global.__GAMES_PAGE__ === "function") global.__GAMES_PAGE__(PAGE)

module.exports = PAGE
