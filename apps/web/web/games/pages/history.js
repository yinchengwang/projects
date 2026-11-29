"use strict"
/**
 * history —— 历史记录
 *
 * 与排行榜分开：排行榜按分数排看最高，历史按时间排看过程。
 */

const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")

const GAMES = [
  { key: "snake", label: "贪吃蛇" },
  { key: "game2048", label: "2048" },
  { key: "sudoku", label: "数独" },
  { key: "match3", label: "消消乐" }
]

const PAGE = {
  data: {
    title: "历史记录",
    game: "",
    games: GAMES,
    history: [],
    loading: false
  },

  onMount: function () {
    this.refresh()
  },

  render: function (state) {
    const self = this

    const picker = ui.el("select", { class: "game-select" })
    const all = ui.el("option", { value: "", text: "全部游戏" })
    picker.appendChild(all)
    ;(state.games || []).forEach(function (g) {
      const opt = ui.el("option", { value: g.key, text: g.label })
      if (g.key === state.game) opt.setAttribute("selected", "selected")
      picker.appendChild(opt)
    })
    picker.addEventListener("change", function (e) {
      self.onPickGame(e.currentTarget.value)
    })

    const rows = (state.history || []).map(function (h) {
      const d = new Date(h.playedAt)
      const pad = function (n) { return n < 10 ? "0" + n : String(n) }
      const when = (d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes())
      return ui.el("div", { class: "game-hist-row" }, [
        ui.el("span", { class: "game-hist-when", text: when }),
        ui.el("span", { class: "game-hist-game", text: h.game }),
        ui.el("span", { class: "game-hist-score", text: String(h.score) }),
        ui.el("span", { class: "game-hist-meta", text: "用时 " + formatDuration(h.durationMs) })
      ])
    })

    return ui.el("div", { class: "games-page" }, [
      ui.pageHead({ eyebrow: "历史记录", title: state.title, sub: "按时间倒序" }),
      ui.el("div", { class: "game-toolbar" }, [picker]),
      ui.panel({
        title: "每一局",
        children: [rows.length
          ? ui.el("div", { class: "game-hist-list" }, rows)
          : ui.empty("还没有记录", "玩一局就有了")]
      })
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
    return api.getHistory({ game: this.state.game || undefined, limit: 200 })
      .then(function (list) {
        self.setData({ history: list, loading: false })
      })
      .catch(function (err) {
        self.setData({ loading: false })
        platform.showToast({ title: "读不到历史记录：" + (err && err.message ? err.message : "未知错误") })
      })
  },

  /**
   * 换游戏。
   * @param {string} game
   */
  onPickGame: function (game) {
    this.setData({ game: game, history: [] })
    this.refresh()
  }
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
  const pad = function (n) { return n < 10 ? "0" + n : String(n) }
  if (h > 0) return h + ":" + pad(m) + ":" + pad(s)
  return m + ":" + pad(s)
}

module.exports = PAGE
