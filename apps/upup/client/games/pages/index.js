"use strict"
/**
 * index —— 游戏中心首页
 *
 * 4 个游戏 + 各自「最高 N 分 · M 局」+ 成就墙 + 清空进度。
 * 汇总数据直接取数据库接口 api.getOverview()，不逐个游戏自己算。
 */

const gameStorage = require("../../../shared/games/storage.js")
const achievements = require("../../../shared/games/achievements.js")
const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")

/** 4 个游戏的入口定义 */
const ENTRIES = [
  { key: "snake", label: "贪吃蛇", emoji: "🐍", desc: "经典贪吃蛇 · 越吃越快", path: "/games/pages/snake" },
  { key: "game2048", label: "2048", emoji: "🔢", desc: "数字合成 · 挑战 2048", path: "/games/pages/game2048" },
  { key: "sudoku", label: "数独", emoji: "🔲", desc: "五章关卡 · 逻辑推理", path: "/games/pages/sudoku" },
  { key: "match3", label: "消消乐", emoji: "💎", desc: "六章 50 关 · 特效消除", path: "/games/pages/match3" }
]

const PAGE = {
  data: {
    title: "游戏中心",
    entries: [],
    showAchievements: false,
    achievements: [],
    // 数据库里已解锁的成就 id（成就墙的解锁状态只看它）
    achievementIds: [],
    unlockedCount: 0,
    achievementTotal: 0
  },

  onMount: function () {
    const self = this
    gameStorage.migrate()
    const api = this.api || require("../../../shared/games/api.js")
    // 成就解锁同步进数据库（排行榜页要显示成就数）
    achievements.setApi(api)
    return gameStorage.migrateToDatabase(api).then(function () {
      return self.refresh()
    }).catch(function () {
      return self.refresh()
    })
  },

  /**
   * 渲染。
   * @param {object} state
   * @returns {object} DOM 节点
   */
  render: function (state) {
    const self = this

    const cards = (state.entries || []).map(function (e) {
      return ui.el("a", { class: "game-entry", href: e.path }, [
        ui.el("span", { class: "game-entry-label", text: e.emoji + " " + e.label }),
        ui.el("span", { class: "game-entry-desc", text: e.desc }),
        ui.el("span", { class: "game-entry-best", text: e.best })
      ])
    })

    const toggle = ui.el("button", {
      class: "game-btn",
      text: state.showAchievements ? "收起成就墙" : "成就墙 · " + (state.unlockedCount || 0) + "/" + (state.achievementTotal || 0)
    })
    toggle.addEventListener("click", function () { self.onToggleAchievements() })

    const clearButton = ui.el("button", { class: "game-btn", text: "清空全部进度" })
    clearButton.addEventListener("click", function () { self.onClear() })

    const achievementNodes = (state.achievements || []).map(function (a) {
      return ui.el("div", { class: "game-achievement" + (a.unlocked ? " is-unlocked" : "") }, [
        ui.el("span", { class: "game-achievement-emoji", text: a.emoji }),
        ui.el("span", { class: "game-achievement-name", text: a.name }),
        ui.el("span", { class: "game-achievement-desc", text: a.desc })
      ])
    })

    return ui.el("div", { class: "games-page" }, [
      ui.pageHead({ eyebrow: "游戏中心", title: "挑一个玩玩", sub: "成绩与进度存在本机数据库里" }),
      ui.el("div", { class: "game-grid" }, cards),
      ui.el("div", { class: "game-grid" }, [
        ui.el("a", { class: "game-entry", href: "/games/pages/leaderboard" }, [
          ui.el("span", { class: "game-entry-label", text: "🏆 排行榜" }),
          ui.el("span", { class: "game-entry-desc", text: "每个游戏一张榜 · 自己的历史成绩" })
        ]),
        ui.el("a", { class: "game-entry", href: "/games/pages/history" }, [
          ui.el("span", { class: "game-entry-label", text: "📜 历史记录" }),
          ui.el("span", { class: "game-entry-desc", text: "按时间倒序 · 每一局都在" })
        ])
      ]),
      ui.panel({
        title: "成就",
        children: [
          ui.el("div", { class: "game-actions" }, [toggle, clearButton]),
          state.showAchievements
            ? ui.el("div", { class: "game-achievements" }, achievementNodes)
            : ui.empty("成就墙收起中", "点上面的按钮展开全部 8 项成就")
        ]
      })
    ])
  },

  /** 读汇总数据 */
  refresh: function () {
    const self = this
    const api = this.api || require("../../../shared/games/api.js")
    // 汇总与成就是两个独立接口，互不依赖 —— 并行发，省一个 RTT。
    // 用 allSettled 而不是 all：成就是附属信息，
    // 它挂了不该把成绩汇总（首页的主功能）一起拖下水。
    return Promise.allSettled([api.getOverview(), api.getAchievements()]).then(function (res) {
      const overviewRes = res[0]
      const achRes = res[1]
      // 成绩汇总失败 → 这一块降级成「读不到成绩」
      const overview = overviewRes.status === "fulfilled" ? (overviewRes.value || {}) : null
      const bestMap = {
        snake: "最高 " + ((overview && overview.snake && overview.snake.best) || 0) + " 分 · " +
               ((overview && overview.snake && overview.snake.plays) || 0) + " 局",
        game2048: "最高 " + ((overview && overview.game2048 && overview.game2048.best) || 0) + " 分 · " +
               ((overview && overview.game2048 && overview.game2048.plays) || 0) + " 局",
        sudoku: "最高 " + ((overview && overview.sudoku && overview.sudoku.best) || 0) + " 分 · " +
               ((overview && overview.sudoku && overview.sudoku.plays) || 0) + " 局",
        match3: "最高 " + ((overview && overview.match3 && overview.match3.best) || 0) + " 分 · " +
               ((overview && overview.match3 && overview.match3.plays) || 0) + " 局"
      }
      // 成就失败 → 只让成就这块降级（数字显示 0），不影响上面的汇总
      const achList = achRes.status === "fulfilled" ? (achRes.value || []) : []
      self.setData({
        entries: ENTRIES.map(function (e) {
          return {
            key: e.key, label: e.label, emoji: e.emoji, desc: e.desc,
            path: e.path,
            best: overview ? (bestMap[e.key] || "还没玩过") : "读不到成绩"
          }
        }),
        // 成就数与成就墙用同一个数据源（数据库）——
        // 之前折叠处读 DB、展开处读本地，迁移没跑完时两处数字会打架
        unlockedCount: achList.length,
        achievementTotal: achievements.ALL_IDS.length,
        // 数据库只存了「哪些成就解锁了」，元数据（名字/描述/表情）还是本地的
        achievementIds: achList.map(function (a) { return a.id })
      })
    })
  },

  /** 展开 / 收起成就墙 */
  onToggleAchievements: function () {
    if (this.state.showAchievements) {
      this.setData({ showAchievements: false })
      return
    }
    // 成就的**解锁状态**统一来自数据库（refresh 时拉过一次 achievementIds），
    // 元数据（名字/描述/表情）来自本地常量表 —— 两边合成一份完整的墙。
    // 这样折叠处显示的数字与展开处点亮的是同一份数据。
    const unlockedMap = {}
    ;(this.state.achievementIds || []).forEach(function (id) { unlockedMap[id] = true })
    let list = []
    try {
      list = achievements.getAchievementList().map(function (a) {
        return Object.assign({}, a, { unlocked: !!unlockedMap[a.id] })
      })
    } catch (e) {
      list = []
    }
    this.setData({ showAchievements: true, achievements: list })
  },

  /** 清空全部游戏存档（本地 + 数据库） */
  onClear: function () {
    const self = this
    const api = this.api || require("../../../shared/games/api.js")
    return platform.showModal({
      title: "清空所有数据",
      content: "将删除全部最高分、关卡进度与成就（含数据库里的历史成绩），且不可恢复。确认继续？",
      confirmText: "确认清空",
      confirmColor: "#e53e3e"
    }).then(function (r) {
      // 取消就直接结束 —— 提示也放在守卫里面，
      // 否则链条继续往下走会弹一个「已清空」的假提示
      if (!r.confirm) return null
      // 数据库也要清 —— 首页现在读的是数据库，
      // 只清本地的话清完首页还显示旧最高分与旧局数，两边永久不一致
      //
      // 清库失败**不能**当成功：吞掉错误会清掉本地、弹「已清空」，
      // 而数据库里的成绩一条没删 —— 用户下次刷新旧最高分原样回来，
      // 本地与数据库从「永久不一致」变成「反复出现」。
      // 所以失败时：不清本地、不清状态、弹错误提示。
      // （失败时两边都没动，本地与数据库仍是一致的。）
      //
      // 「没有 clearAll 这个能力」同样算失败，不能当成功：
      // 若此时 resolve 走成功分支，会清掉本地、弹「已清空」，
      // 而数据库一条没删 —— 与「清库失败」是同一个不一致模式，
      // 只是触发条件换成了「接口不存在」。
      // 所以这里主动 reject，让它落到下面的错误分支：不清本地、弹错误提示。
      const clearDb = api && typeof api.clearAll === "function"
        ? api.clearAll()
        : Promise.reject(new Error("清库接口不可用"))
      return clearDb.then(function () {
        // 本地只删不种（storage.resetAll 不再重种老键）
        gameStorage.resetAll()
        self.setData({ showAchievements: false, achievements: [], achievementIds: [], unlockedCount: 0 })
        return self.refresh()
      }).then(function () {
        // 注意：platform.showToast 目前**不消费** opts.icon（它是纯装饰性参数），
        // 所以「已清空」与「清空失败」在视觉上完全一样 —— 用户只能靠文案区分。
        // 这里靠文案区分：成功是「已清空」，失败是「清空失败：xxx」。
        // （要真正区分开，得改 platform.showToast，那是全站共享模块，留作后续项。）
        platform.showToast({ title: "已清空", icon: "success" })
        return null
      }).catch(function (err) {
        platform.showToast({
          title: "清空失败：" + (err && err.message ? err.message : "数据库清空出错"),
          icon: "error"
        })
        return null
      })
    })
  }
}

if (typeof global !== "undefined" && typeof global.__GAMES_PAGE__ === "function") global.__GAMES_PAGE__(PAGE)

module.exports = PAGE
