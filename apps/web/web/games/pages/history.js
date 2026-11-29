"use strict"
/**
 * history —— 历史记录
 *
 * 与排行榜分开：排行榜按分数排看最高，历史按时间排看过程。
 */

const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")
const common = require("./common.js")

const PAGE = {
  data: {
    title: "历史记录",
    game: "",
    games: common.GAMES,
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
      return ui.el("div", { class: "game-hist-row" }, [
        ui.el("span", { class: "game-hist-when", text: common.formatTime(h.playedAt) }),
        ui.el("span", { class: "game-hist-game", text: common.gameLabel(h.game) }),
        ui.el("span", { class: "game-hist-score", text: String(h.score) }),
        ui.el("span", { class: "game-hist-meta", text: "用时 " + common.formatDuration(h.durationMs) + common.levelSuffix(h) + metaSuffix(h) })
      ])
    })

    return ui.el("div", { class: "games-page" }, [
      ui.pageHead({ eyebrow: "历史记录", title: state.title, sub: "按时间倒序" }),
      ui.el("div", { class: "game-toolbar" }, [picker]),
      ui.panel({
        title: "每一局",
        children: [state.loading && !rows.length
          ? ui.empty("读表中…", "马上就好")
          : (rows.length
            ? ui.el("div", { class: "game-hist-list" }, rows)
            : ui.empty("还没有记录", "玩一局就有了"))]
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
 * 一行后面的补充说明。
 *
 * 与排行榜页同一套口径（detail.won / detail.stars）：
 * 失败局标「未通关」，通关局标「N 星」。
 * 两页看的是同一批数据，信息量不该不一致。
 *
 * level 文案（关卡号 / 难度）由 common.levelSuffix 拼在**前面** ——
 * 与排行榜页共用同一套映射与同一个拼接顺序，两页不会各写一遍后走样。
 * （用户横跳两页看到的应是同一句话的同一种排列。）
 *
 * @param {object} h 一条历史
 * @returns {string}
 */
function metaSuffix (h) {
  const detail = (h && h.detail) || {}
  if (detail.won === false) return " · 未通关"
  if (detail.won === true && detail.stars) return " · " + detail.stars + " 星"
  return ""
}

if (typeof global !== "undefined" && typeof global.__GAMES_PAGE__ === "function") global.__GAMES_PAGE__(PAGE)

module.exports = PAGE
