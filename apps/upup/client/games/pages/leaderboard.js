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
const leaderboardFeature = require("../../../shared/features/games/leaderboard/browser.js")

const PAGE = {
  data: {
    title: "排行榜",
    game: "snake",
    games: common.GAMES,
    scores: [],
    stats: {},
    loading: false
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    const self = this

    const originalSetData = this.setData
    // browser.js 的 setData 会清空重建 #app-main；用函数引用判定避免 CJS 单例二次进入形成包装链。
    // 必须放在所有 setData 之前（含 refresh()）：refresh 先跑会让它在包装生效前重绘整树，
    // 功能实例随后挂到已被摘除的旧容器上 → 首屏空白（与 trip/pages/detail.js 同一坑）。
    if (this.__wrappedOriginalSetData !== originalSetData && this.__wrappedSetData !== originalSetData) {
      this.setData = function (patch) {
        originalSetData.call(self, patch)
        // 重入守卫：页面内部写快照不应再次触发卸载/重挂。
        if (self.__remounting) return
        if (self.features && self.features.length) {
          self.__remounting = true
          try {
            self.__unmountFeatures()
            self.__mountFeatures(self.rootElement)
          } finally {
            self.__remounting = false
          }
        }
      }
      this.__wrappedSetData = this.setData
      this.__wrappedOriginalSetData = originalSetData
    }

    this.refresh()
    this.__mountFeatures(this.rootElement)
  },

  onUnmount: function () {
    this.__unmountFeatures()
  },

  /** 测试桩的根节点没有 querySelector 方法，取不到容器就返回 null */
  __findFeatureBox: function (root) {
    if (!root || typeof root.querySelector !== "function") return null
    return root.querySelector("#gm-feature-root")
  },

  /** 只写 data / state，不触发整树重绘 */
  __assignData: function (patch) {
    Object.keys(patch || {}).forEach(function (key) {
      this.data[key] = patch[key]
      if (this.state) this.state[key] = patch[key]
    }, this)
  },

  /** 从功能核写回页面兼容快照 */
  __writeFeatureSnapshot: function (handle) {
    const vm = handle && handle.core ? handle.core.view() : null
    if (!vm) return
    this.__assignData({
      scores: vm.rows.map(function (r) {
        return { id: r.id, game: r.game, user: r.user, score: r.score, playedAt: r.playedAt }
      }),
      stats: vm.stats,
      loading: vm.loading,
      error: vm.error
    })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = leaderboardFeature.mount(box, {
      api: this.api || require("../../../shared/games/api.js"),
      games: common.GAMES,
      onChanged: function () { /* 快照由下轮 setData 或 refresh 同步 */ }
    })
    this.features.push(handle)
    this.__writeFeatureSnapshot(handle)
  },

  /** 卸载功能实例 */
  __unmountFeatures: function () {
    ;(this.features || []).forEach(function (f) {
      if (f && typeof f.unmount === "function") f.unmount()
    })
    this.features = []
  },

  render: function (state) {
    if (this.features && this.features.length) {
      return ui.el("div", { id: "gm-feature-root" })
    }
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
        ui.el("span", { class: "game-rank-meta", text: common.formatTime(s.playedAt) + common.metaSuffix(s) })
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

    return ui.el("div", { class: "games-page", id: "gm-feature-root" }, [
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

if (typeof global !== "undefined" && typeof global.__GAMES_PAGE__ === "function") global.__GAMES_PAGE__(PAGE)

module.exports = PAGE
