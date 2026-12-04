"use strict"
/**
 * game2048 —— 2048（Canvas 2d）
 *
 * 引擎在 shared/games/game2048.js（零 wx 依赖，纯逻辑）。
 * 与小程序版的差异只有「怎么拿到 canvas」：换成 getBoundingClientRect。
 *
 * 功能类接入（与 snake 同构）：逻辑与渲染已抽到
 * shared/features/games/game2048/{core,browser}.js，页面只负责把容器交给它。
 * 页面自己的 legacy 实现（__game + draw + doMove + finishGame）保留给
 * 「取不到功能类容器」的路径（测试桩 / dom-stub harness）：功能类挂上后
 * render() 只返回一个空容器，绘制与键盘都归功能类所有，不会两份实现同时跑。
 */

const g2048 = require("../../../shared/games/game2048.js")
const gameStorage = require("../../../shared/games/storage.js")
const achievements = require("../../../shared/games/achievements.js")
const vibrate = require("../../../shared/games/vibrate.js")
const adapter = require("../../../shared/games/engine-adapter.js")
const common = require("./common.js")
const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")
const game2048Feature = require("../../../shared/features/games/game2048/browser.js")

/**
 * canvas 2d 上下文与像素尺寸注入（浏览器侧从真实 canvas 取，测试桩回退默认值）。
 *
 * 注意 2048 的尺寸口径与 snake 不同：功能类读的是 {width, height}，
 * 不是 snake 的 {w, h} —— 传错时 canvas 位图尺寸会变成 NaN。
 */
function makeCanvasInject () {
  const getContext = function (canvas) {
    return canvas && typeof canvas.getContext === "function" ? canvas.getContext("2d") : null
  }
  const getSize = function () {
    // 2048 是正方形棋盘：宽高同值（legacy attachCanvas 的兜底值也是 320）
    return { width: 320, height: 320 }
  }
  return { getContext: getContext, getSize: getSize }
}

const PAGE = {
  data: {
    score: 0,
    best: 0,
    status: "ready", // ready | playing | won | over
    hasWon: false,
    keepGoing: false,
    achievementToast: null
  },

  /**
   * 用时上限（毫秒）。
   *
   * 2048 是纯手动操作，一局从开局到死通常在 2~4 分钟；
   * 5 分钟对绝大多数人是宽松的，
   * 超出的每秒扣 1 分 —— 磨蹭不操作的人拿不到额外收益。
   */
  TIME_CAP: 5 * 60 * 1000,

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    this.__timer = null
    this.__canvas = null
    this.__ctx = null
    this.__size = null
    this.__unsubscribe = null
    // 引擎由功能类持有（legacy 的 __game 只在 onStart 时才建，见下方 onStart）

    const self = this
    try {
      // 成就解锁同步进数据库
      achievements.setApi(this.api || require("../../../shared/games/api.js"))
      this.__unsubscribe = achievements.subscribe(function (a) {
        self.setData({ achievementToast: { title: a.name, desc: a.desc } })
      })
    } catch (e) {
      this.__unsubscribe = null
    }

    // 最高分：数据库是唯一真相（迁移后老 localStorage 键已被删掉）。
    // 先用本地值垫一下（同步显示），再异步拉数据库的权威值。
    this.setData({ best: gameStorage.get2048BestScore() })
    this.refreshBest()

    const originalSetData = this.setData
    // browser.js 的 setData 会清空重建 #app-main；用函数引用判定避免 CJS 单例二次进入形成包装链。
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
    this.__mountFeatures(this.rootElement)
    // 功能类浏览器路径由 browser.js 自己注册 onKey；只有未挂上（如 dom-stub 路径）
    // 才注册 legacy 键盘监听，避免方向键同时驱动两套引擎。
    if (!(this.features && this.features.length)) this.bindKeyboard()
  },

  onUnmount: function () {
    if (typeof this.__unsubscribe === "function") this.__unsubscribe()
    if (this.__keyHandler && typeof window !== "undefined" && typeof window.removeEventListener === "function") {
      window.removeEventListener("keydown", this.__keyHandler)
      this.__keyHandler = null
    }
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
      score: vm.score,
      best: vm.best,
      status: vm.status,
      hasWon: vm.hasWon,
      keepGoing: vm.keepGoing
    })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const self = this
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    this.__featureSettled = false
    this.__featureWinEvaluated = false
    this.__featureStartedAt = Date.now()
    const inject = makeCanvasInject()
    const handle = game2048Feature.mount(box, {
      bestScore: gameStorage.get2048BestScore(),
      timeCap: this.TIME_CAP,
      getContext: inject.getContext,
      // 2048 的 getSize 要 {width, height}（不是 snake 的 {w, h}）
      getSize: inject.getSize,
      onChanged: function (vm) {
        // core.view().best 恒等于 mount 时注入的存档值，move() 从不更新它，
        // 故这里改用实时 score 与存档比较：超过才写回（storage 内部也会再比一次）。
        const score = vm ? Number(vm.score) || 0 : 0
        if (score > Number(gameStorage.get2048BestScore())) {
          gameStorage.update2048BestScore(score)
        }

        // 成就评估：core 的 view 不暴露 mergedTile，只能按「首次达成 2048」评估。
        // hasWon 在继续游戏后会收敛为 false，所以只认第一次为 true 的那一刻。
        if (vm && vm.hasWon && !vm.keepGoing && !self.__featureWinEvaluated) {
          self.__featureWinEvaluated = true
          achievements.evaluate({ type: "game2048.merge", tileValue: 2048 })
        }

        // 功能类 core 的 over 由 onKey→move() 产出，不经过页面的 legacy doMove()/finishGame()，
        // 故状态转 over 时按页面真实签名结算一次（onChanged 在 over 态会重复触发，
        // 用 __featureSettled 做幂等闸门；每次重新 mount 新 core 时复位）。
        if (vm && vm.status === "over" && !self.__featureSettled) {
          self.__featureSettled = true
          const now = Date.now()
          // skipTimePenalty：功能类 core 的 move() 已经按 timeCap 扣过超时分，
          // 这里的 score 是扣完的分，不能再用 durationMs 扣第二遍。
          self.saveResult(score, now - (self.__featureStartedAt || now), { skipTimePenalty: true })
        }
      }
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

  /**
   * 从数据库刷新最高分。
   *
   * 数据库是唯一真相；读不到时保留本地兜底值（接口失败不打断游戏）。
   * @returns {Promise<number>}
   */
  refreshBest: function () {
    const self = this
    const api = this.api || require("../../../shared/games/api.js")
    return common.fetchBestScore(api, "game2048", gameStorage.get2048BestScore())
      .then(function (best) {
        self.setData({ best: best })
        // 引擎的 bestScore 也同步成权威值（legacy 引擎自己也会用它做本局比较）
        if (self.__game && best > (self.__game.bestScore || 0)) {
          self.__game.bestScore = best
        }
        return best
      })
  },

  /**
   * 渲染。
   *
   * 功能类挂上后这里只返回一个空容器：内容由 browser.js 自己渲染，
   * 走 setData → 重挂链时新容器能被 __findFeatureBox 找到。
   * @param {object} state
   * @returns {object} DOM 节点
   */
  render: function (state) {
    if (this.features && this.features.length) {
      return ui.el("div", { id: "gm-feature-root" })
    }
    const self = this
    const canvas = ui.el("canvas")
    this.__canvas = canvas

    const dirButtons = ["up", "down", "left", "right"].map(function (d) {
      const label = { up: "↑", down: "↓", left: "←", right: "→" }[d]
      const button = ui.el("button", { class: "game-dir", text: label })
      button.addEventListener("click", function () { self.doMove(d) })
      return button
    })

    const startButton = ui.el("button", { class: "game-btn primary", text: "开始新局" })
    startButton.addEventListener("click", function () { self.onStart() })

    const children = [
      ui.el("div", { class: "game-canvas-wrap square" }, [canvas]),
      ui.el("div", { class: "game-dirs" }, dirButtons),
      ui.el("div", { class: "game-actions" }, [startButton])
    ]

    // 本局已结束（status === "over"）时不再显示「结束本局」——
    // 结算已经写过一次了，重复的按钮只会让人以为还能再结算一次。
    if (state.hasWon && !state.keepGoing && state.status !== "over") {
      const keepButton = ui.el("button", { class: "game-btn", text: "继续挑战" })
      keepButton.addEventListener("click", function () { self.onKeepGoing() })
      const endButton = ui.el("button", { class: "game-btn", text: "结束本局" })
      endButton.addEventListener("click", function () { self.onEndWin() })
      children.push(ui.el("div", { class: "game-actions" }, [keepButton, endButton]))
    }

    // id 让 legacy 树自举：功能类挂上后的第一次重挂也能取到容器（与 snake/数独/三消一致）
    return ui.el("div", { class: "games-page", id: "gm-feature-root" }, [
      ui.pageHead({
        eyebrow: "2048",
        title: "得分 " + (state.score || 0),
        sub: "最高 " + (state.best || 0) + " 分 · " + statusText(state.status)
      }),
      ui.hero({
        title: state.hasWon ? "已合成 2048！" : "相同数字合并",
        sub: "方向按钮或键盘方向键控制",
        children: children
      }),
      state.achievementToast
        ? ui.panel({ title: "成就解锁", children: [ui.el("p", { text: state.achievementToast.title || "已解锁新成就" })] })
        : null
    ].filter(Boolean))
  },

  /** 画布进 DOM 后调用（浏览器入口负责时机） */
  attachCanvas: function () {
    if (!this.__canvas) return
    const canvas = this.__canvas
    if (typeof canvas.getContext !== "function") return
    const rect = typeof canvas.getBoundingClientRect === "function"
      ? canvas.getBoundingClientRect()
      : { width: canvas.clientWidth, height: canvas.clientHeight }
    const width = Math.round((rect && rect.width) || canvas.clientWidth || 320)
    if (width === 0) return

    const ctx = canvas.getContext("2d")
    if (!ctx) return
    const dpr = (typeof window !== "undefined" && window.devicePixelRatio) || 1
    canvas.width = width * dpr
    canvas.height = width * dpr
    if (typeof ctx.scale === "function") ctx.scale(dpr, dpr)
    this.__ctx = ctx
    this.__size = { w: width, h: width }
    this.draw()
  },

  /** 绘制（逐字照搬小程序版） */
  draw: function () {
    const ctx = this.__ctx
    const size = this.__size
    if (!ctx || !size) return
    const state = this.__game
    if (!state) return

    const cells = g2048.CONFIG.GRID_SIZE
    const cell = size.w / cells
    const gap = 8
    const pad = gap

    ctx.clearRect(0, 0, size.w, size.w)

    // 棋盘底色
    ctx.fillStyle = "#3c3a32"
    this.roundRect(ctx, 0, 0, size.w, size.w, 12)
    ctx.fill()

    const board = state.board
    for (let r = 0; r < cells; r++) {
      for (let c = 0; c < cells; c++) {
        const value = board[r][c]
        if (value === 0) continue

        const x = pad + c * cell + gap / 2
        const y = pad + r * cell + gap / 2
        const w = cell - gap
        const h = cell - gap

        ctx.fillStyle = g2048.getTileColor(value)
        this.roundRect(ctx, x, y, w, h, 8)
        ctx.fill()

        ctx.fillStyle = g2048.getTextColor(value)
        ctx.font = "bold " + (value >= 1024 ? 28 : value >= 128 ? 34 : 40) + "px sans-serif"
        ctx.textAlign = "center"
        ctx.textBaseline = "middle"
        ctx.fillText(String(value), x + w / 2, y + h / 2)
      }
    }
  },

  /** 圆角矩形路径（照搬小程序版，含 beginPath） */
  roundRect: function (ctx, x, y, w, h, r) {
    ctx.beginPath()
    ctx.moveTo(x + r, y)
    ctx.lineTo(x + w - r, y)
    ctx.quadraticCurveTo(x + w, y, x + w, y + r)
    ctx.lineTo(x + w, y + h - r)
    ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h)
    ctx.lineTo(x + r, y + h)
    ctx.quadraticCurveTo(x, y + h, x, y + h - r)
    ctx.lineTo(x, y + r)
    ctx.quadraticCurveTo(x, y, x + r, y)
    ctx.closePath()
  },

  /** 键盘方向控制（legacy 路径；功能类挂上时由 browser.js 持有） */
  bindKeyboard: function () {
    if (typeof window === "undefined" || typeof window.addEventListener !== "function") return
    const self = this
    this.__keyHandler = function (event) {
      const map = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right" }
      const dir = map[event && event.key]
      if (!dir) return
      if (typeof event.preventDefault === "function") event.preventDefault()
      self.doMove(dir)
    }
    window.addEventListener("keydown", this.__keyHandler)
  },

  /** 开新局 */
  onStart: function () {
    // 新一局 = 新的 state 对象 → 结算闸门的标记自然失效，这一局可以正常结算。
    // 引擎的 bestScore 用**历史**最高分（数据库的权威值，本地兜底）初始化。
    this.__game = g2048.createInitialState(this.state.best || gameStorage.get2048BestScore())
    this.__startedAt = Date.now()
    this.setData({ score: 0, status: "playing", hasWon: false, keepGoing: false })
    this.draw()
  },

  /** 达成 2048 后选择继续 */
  onKeepGoing: function () {
    g2048.keepGoing(this.__game)
    this.setData({ keepGoing: true })
  },

  /** 达成 2048 后选择结束本局 */
  onEndWin: function () {
    this.finishGame()
  },

  /** 执行移动 */
  doMove: function (direction) {
    if (this.state.status !== "playing") return
    if (this.__game.hasWon && !this.__game.keepGoing) return

    const result = g2048.move(this.__game, direction)
    if (!result.moved) return

    // 合并出 2048 / 4096 时评估成就
    if (result.mergedTile >= 2048) {
      achievements.evaluate({ type: "game2048.merge", tileValue: result.mergedTile })
    }

    this.setData({
      score: this.__game.score,
      // 引擎的 bestScore 是**本局**最高分，本页的 best 是**历史**最高分
      // （来自数据库）。两者取大：本局超了历史纪录时立刻能看到。
      best: Math.max(this.state.best || 0, this.__game.bestScore),
      hasWon: this.__game.hasWon,
      keepGoing: this.__game.keepGoing
    })

    vibrate.trigger()
    this.draw()

    if (this.__game.isGameOver) this.finishGame()
  },

  /** 结束并持久化最高分 */
  finishGame: function () {
    // 幂等守卫：同一局只结算一次。
    //
    // 2048 是**真实用户可达**的重复结算路径：
    // finishGame() 把 status 置为 over，但 hasWon 仍为 true，
    // render() 里「结束本局」按钮还会渲染出来 → 用户可以反复点，
    // 每次点都写一条成绩 —— 排行榜出现重复行、plays 虚高、名次错乱。
    if (!adapter.claimSettlement(this.__game)) return

    const score = this.__game.score
    const durationMs = Date.now() - (this.__startedAt || Date.now())
    gameStorage.update2048BestScore(score)
    this.saveResult(score, durationMs)
    this.setData({ status: "over" })
    this.draw()
  },

  /**
   * 记录本局成绩。
   *
   * 两条结算路径的用时惩罚来源不同，必须区分：
   *   - 功能类路径（__mountFeatures 的 onChanged）：核心 move() 已按 timeCap
   *     扣过超时分，传进来的 score 是**扣完**的分，这里再扣就扣了两遍。
   *   - legacy 路径（doMove() → finishGame()）：页面自己的引擎没有时间惩罚，
   *     必须由 computeScore 用 durationMs 扣，行为保持原样（与 snake 同坑同解）。
   *
   * @param {number} score
   * @param {number} durationMs
   * @param {{skipTimePenalty?: boolean}} [opts] skipTimePenalty 为 true 时不再扣用时
   * @returns {Promise<object>}
   */
  saveResult: function (score, durationMs, opts) {
    const self = this
    const o = opts || {}
    const api = this.api || require("../../../shared/games/api.js")
    const { computeScore } = require("../../../shared/games/scoring.js")
    const final = computeScore({
      base: score,
      durationMs: durationMs,
      // timeCap 传 0 = 不限用时 = 不扣分（见 scoring.js 的 timeCap 语义）。
      timeCap: o.skipTimePenalty ? 0 : this.TIME_CAP
    })
    return api.saveScore({
      game: "game2048",
      score: final,
      durationMs: durationMs,
      level: 1
    }).then(function (r) {
      if (r.isBest) {
        platform.showToast({ title: "新纪录！" + final + " 分", icon: "success" })
      }
      // 最高分以数据库为准：写完这局再拉一次统计。
      // （saveScore 返回的 score 是**本局分**不是最高分，不能直接拿来用。）
      return self.refreshBest().then(function () { return r })
    }).catch(function () {
      // 写库失败不打断游戏
    })
  }
}

/**
 * 状态文案。
 * @param {string} status
 * @returns {string}
 */
function statusText (status) {
  if (status === "playing") return "进行中"
  if (status === "won") return "已合成 2048"
  if (status === "over") return "已结束"
  return "准备好了吗？"
}

if (typeof global !== "undefined" && typeof global.__GAMES_PAGE__ === "function") global.__GAMES_PAGE__(PAGE)

module.exports = PAGE
