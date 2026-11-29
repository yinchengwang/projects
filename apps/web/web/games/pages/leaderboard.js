"use strict"
/**
 * leaderboard —— 排行榜
 *
 * 每个游戏一张榜，显示前 20 名 + 自己的统计（最高分、名次、局数、平均分）。
 * 数据来自 /api/games/scores 与 /api/games/scores/stats。
 */

const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")

/** 可选的游戏（与游戏中心的入口一致） */
const GAMES = [
  { key: "snake", label: "贪吃蛇" },
  { key: "game2048", label: "2048" },
  { key: "sudoku", label: "数独" },
  { key: "match3", label: "消消乐" }
]

const PAGE = {
  data: {
    title: "排行榜",
    game: "snake",
    games: GAMES,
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
      const rank = i + 1
      return ui.el("div", { class: "game-rank-row" + (rank === 1 ? " is-top" : "") }, [
        ui.el("span", { class: "game-rank-no", text: String(rank) }),
        ui.el("span", { class: "game-rank-score", text: String(s.score) }),
        ui.el("span", { class: "game-rank-meta", text: formatTime(s.playedAt) + (s.level ? " · 等级 " + s.level : "") })
      ])
    })

    const stats = state.stats || {}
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
        children: [rows.length
          ? ui.el("div", { class: "game-rank-list" }, rows)
          : ui.empty("还没有成绩", "去玩一局，这里就有记录了")]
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
 * 时间戳转可读串。
 * @param {number} ts
 * @returns {string}
 */
function formatTime (ts) {
  if (!ts) return ""
  const d = new Date(ts)
  const pad = function (n) { return n < 10 ? "0" + n : String(n) }
  return (d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes())
}

module.exports = PAGE
