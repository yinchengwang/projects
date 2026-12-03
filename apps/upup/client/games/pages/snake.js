"use strict"
/**
 * snake —— 贪吃蛇（Canvas 2d）
 *
 * 引擎在 shared/games/snake.js（零 wx 依赖，纯逻辑）。
 * 本文件负责：状态管理、Canvas 绘制、方向控制、定时循环。
 *
 * 与小程序版的差异只有「怎么拿到 canvas」：
 *   小程序：wx.createSelectorQuery().select('#snake-canvas').fields({node:true,size:true})
 *   Web   ：getBoundingClientRect + canvas.getContext('2d')
 * 绘制代码逐字保留 —— Canvas 2D API 两边完全一致。
 */

const snake = require("../../../shared/games/snake.js")
const gameStorage = require("../../../shared/games/storage.js")
const achievements = require("../../../shared/games/achievements.js")
const vibrate = require("../../../shared/games/vibrate.js")
const adapter = require("../../../shared/games/engine-adapter.js")
const common = require("./common.js")
const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")
const snakeFeature = require("../../../shared/features/games/snake/browser.js")

/** canvas 2d 上下文与像素尺寸注入（浏览器侧从真实 canvas 取，测试桩回退默认值） */
function makeCanvasInject () {
  const getContext = function (canvas) {
    return canvas && typeof canvas.getContext === "function" ? canvas.getContext("2d") : null
  }
  const getSize = function () {
    return { w: 320, h: 240 }
  }
  return { getContext: getContext, getSize: getSize }
}

const PAGE = {
  data: {
    score: 0,
    best: 0,
    status: "ready", // ready | playing | paused | over
    gridWidth: snake.SNAKE_CONFIG.GRID_WIDTH,
    gridHeight: snake.SNAKE_CONFIG.GRID_HEIGHT,
    achievementToast: null
  },

  /**
   * 用时上限（毫秒）。
   *
   * 贪吃蛇速度有下限（MIN_SPEED 50ms/步），吃一个食物 +10 分。
   * 一条蛇从 20 步长到满屏要吃上百个食物，
   * 5 分钟足够打完一局正常的对局，
   * 而磨蹭到 5 分钟以上才开始扣分 —— 每超一秒扣 1 分，
   * 扣的是「赖着不走」的收益，不是正常玩法的收益。
   */
  TIME_CAP: 5 * 60 * 1000,

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    // 游戏状态与页面状态分开放：this.state 是渲染用，this.__game 是引擎状态
    this.__game = snake.createInitialState()
    this.__timer = null
    this.__canvas = null
    this.__ctx = null
    this.__size = null
    this.__unsubscribe = null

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
    this.setData({ best: gameStorage.getSnakeBestScore() })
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
    this.stopLoop()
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
    this.__assignData({ score: vm.score, best: vm.best, status: vm.status })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const self = this
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    this.__featureSettled = false
    this.__featureStartedAt = Date.now()
    const inject = makeCanvasInject()
    const handle = snakeFeature.mount(box, {
      bestScore: gameStorage.getSnakeBestScore(),
      timeCap: this.TIME_CAP,
      getContext: inject.getContext,
      getSize: inject.getSize,
      onChanged: function (vm) {
        // core.view().best 恒等于 mount 时注入的存档值，move() 从不更新它，
        // 故这里改用实时 score 与存档比较：超过才写回（storage 内部也会再比一次）。
        const score = vm ? Number(vm.score) || 0 : 0
        if (score > Number(gameStorage.getSnakeBestScore())) {
          gameStorage.updateSnakeBestScore(score)
        }
        // 功能类 core 的 over 由 onKey→move() 产出，不经过页面的 legacy step()/onGameOver()，
        // 故状态转 over 时直接按页面真实签名结算一次（onChanged 在 over 态会重复触发，
        // 用 __featureSettled 做幂等闸门；每次重新 mount 新 core 时复位）。
        if (vm && vm.status === "over" && !self.__featureSettled) {
          self.__featureSettled = true
          const now = Date.now()
          // skipTimePenalty：功能类 core 的 tick() 已经按 timeCap 扣过超时分，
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
    return common.fetchBestScore(api, "snake", gameStorage.getSnakeBestScore())
      .then(function (best) {
        self.setData({ best: best })
        return best
      })
  },

  /**
   * 渲染。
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
      button.addEventListener("click", function () { self.onDirection(d) })
      return button
    })

    const startButton = ui.el("button", {
      class: "game-btn primary",
      text: state.status === "playing" ? "暂停" : (state.status === "paused" ? "继续" : "开始")
    })
    startButton.addEventListener("click", function () {
      if (state.status === "playing") self.onPause()
      else if (state.status === "paused") self.onResume()
      else self.onStart()
    })

    const restartButton = ui.el("button", { class: "game-btn", text: "重开" })
    restartButton.addEventListener("click", function () { self.onStart() })

    return ui.el("div", { class: "games-page", id: "gm-feature-root" }, [
      ui.pageHead({
        eyebrow: "贪吃蛇",
        title: "得分 " + (state.score || 0),
        sub: "最高 " + (state.best || 0) + " 分 · " + (state.status === "playing" ? "进行中" : statusText(state.status))
      }),
      ui.hero({
        title: "方向按钮或键盘方向键控制",
        sub: "吃到食物长一节，速度会越来越快",
        children: [
          ui.el("div", { class: "game-canvas-wrap" }, [canvas]),
          ui.el("div", { class: "game-dirs" }, dirButtons),
          ui.el("div", { class: "game-actions" }, [startButton, restartButton])
        ]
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
    const height = Math.round((rect && rect.height) || canvas.clientHeight || 240)
    if (width === 0 || height === 0) return

    const ctx = canvas.getContext("2d")
    if (!ctx) return
    const dpr = (typeof window !== "undefined" && window.devicePixelRatio) || 1
    canvas.width = width * dpr
    canvas.height = height * dpr
    if (typeof ctx.scale === "function") ctx.scale(dpr, dpr)
    this.__ctx = ctx
    this.__size = { w: width, h: height }
    this.draw()
  },

  /** 绘制（逐字照搬小程序版） */
  draw: function () {
    const ctx = this.__ctx
    const size = this.__size
    if (!ctx || !size) return
    const state = this.__game
    if (!state) return

    const cols = snake.SNAKE_CONFIG.GRID_WIDTH
    const rows = snake.SNAKE_CONFIG.GRID_HEIGHT
    const cell = Math.min(size.w / cols, size.h / rows)
    const offsetX = (size.w - cell * cols) / 2
    const offsetY = (size.h - cell * rows) / 2

    const grid = snake.getGrid(state)

    ctx.clearRect(0, 0, size.w, size.h)

    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        const x = offsetX + c * cell
        const y = offsetY + r * cell
        const v = grid[r][c]
        if (v === 0) continue

        ctx.beginPath()
        ctx.fillStyle = v === 2 ? "#ff6b6b" : v === 3 ? "#51cf66" : "#38d9a9"
        const inset = v === 3 ? 1 : 2
        this.roundRect(ctx, x + inset, y + inset, cell - inset * 2, cell - inset * 2, v === 3 ? 6 : 4)
        ctx.fill()
      }
    }
  },

  /** 圆角矩形路径（照搬小程序版） */
  roundRect: function (ctx, x, y, w, h, r) {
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

  /** 键盘方向控制 */
  bindKeyboard: function () {
    if (typeof window === "undefined" || typeof window.addEventListener !== "function") return
    const self = this
    this.__keyHandler = function (event) {
      const key = event && event.key
      const map = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right" }
      const dir = map[key]
      if (!dir) return
      if (typeof event.preventDefault === "function") event.preventDefault()
      self.onDirection(dir)
    }
    window.addEventListener("keydown", this.__keyHandler)
  },

  /** 开始 / 重新开始 */
  onStart: function () {
    // 新一局 = 新的 state 对象 → 结算闸门的标记自然失效，这一局可以正常结算
    this.__game = snake.createInitialState()
    this.__startedAt = Date.now()
    this.setData({ status: "playing", score: 0 })
    this.startLoop()
    this.draw()
  },

  /** 暂停 */
  onPause: function () {
    if (this.state.status !== "playing") return
    this.stopLoop()
    this.setData({ status: "paused" })
  },

  /** 继续 */
  onResume: function () {
    if (this.state.status !== "paused") return
    this.setData({ status: "playing" })
    this.startLoop()
  },

  /** 方向按钮 / 键盘 */
  onDirection: function (dir) {
    if (this.state.status !== "playing") return
    const D = snake.Direction
    const map = { up: D.UP, down: D.DOWN, left: D.LEFT, right: D.RIGHT }
    const d = map[dir]
    if (d !== undefined) snake.setDirection(this.__game, d)
  },

  /** 启动定时循环 */
  startLoop: function () {
    const self = this
    this.stopLoop()
    this.__timer = setInterval(function () { self.step() }, this.__game.speed)
  },

  /** 停止定时循环 */
  stopLoop: function () {
    if (this.__timer) {
      clearInterval(this.__timer)
      this.__timer = null
    }
  },

  /** 单步推进（照搬小程序版） */
  step: function () {
    const self = this
    snake.tick(this.__game)

    if (this.__game.score > 0 && this.__game.score % 10 === 0) {
      // 每吃一个食物触发一次成就评估
      achievements.evaluate({ type: "snake.eat", score: this.__game.score })
      vibrate.trigger()
    }

    if (this.__game.isGameOver) {
      this.stopLoop()
      this.onGameOver()
      return
    }

    // 速度随得分提升，同步重启定时器
    this.stopLoop()
    this.__timer = setInterval(function () { self.step() }, this.__game.speed)

    this.setData({ score: this.__game.score })
    this.draw()
  },

  /** 游戏结束结算 */
  onGameOver: function () {
    // 幂等守卫：同一局只结算一次。
    // 结算入口可能被重复触发（定时器与手动同时触发、渲染重入），
    // 不挡住就会一局写多条成绩 —— 排行榜出现重复行、plays 虚高。
    if (!adapter.claimSettlement(this.__game)) return

    const score = this.__game.score
    const durationMs = Date.now() - (this.__startedAt || Date.now())
    gameStorage.updateSnakeBestScore(score)
    achievements.evaluate({ type: "snake.gameOver", score })
    this.saveResult(score, durationMs)

    this.setData({ status: "over", score: score })
    this.draw()
    platform.vibrateLong()
    platform.showToast({ title: "游戏结束，得分 " + score, icon: "none" })
  },

  /**
   * 记录本局成绩。
   *
   * 两条结算路径的用时惩罚来源不同，必须区分：
   *   - 功能类路径（__mountFeatures 的 onChanged）：核心 tick() 已按 timeCap
   *     扣过超时分，传进来的 score 是**扣完**的分，这里再扣就扣了两遍。
   *   - legacy 路径（step() → onGameOver()）：页面自己的引擎没有时间惩罚，
   *     必须由 computeScore 用 durationMs 扣，行为保持原样。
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
      // 功能类已经在 core 里扣过时间，这里不能再扣；legacy 路径没扣过，故保留 TIME_CAP。
      timeCap: o.skipTimePenalty ? 0 : this.TIME_CAP
    })
    return api.saveScore({
      game: "snake",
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
  if (status === "paused") return "已暂停"
  if (status === "over") return "已结束"
  return "准备好了吗？"
}

if (typeof global !== "undefined" && typeof global.__GAMES_PAGE__ === "function") global.__GAMES_PAGE__(PAGE)

module.exports = PAGE
