"use strict"
/**
 * sudoku —— 数独
 *
 * 章节选择 → 9x9 棋盘 → 数字键盘填入。
 * 引擎在 shared/games/sudoku.js（零 wx 依赖，纯逻辑）。
 *
 * 与小程序版的差异：wx:for 的拍平数组改由 DOM 直接生成；
 * 其余交互逻辑（解锁检查、评星、成就、进度持久化）逐字沿用。
 */

const sudoku = require("../../../shared/games/sudoku.js")
const gameStorage = require("../../../shared/games/storage.js")
const achievements = require("../../../shared/games/achievements.js")
const vibrate = require("../../../shared/games/vibrate.js")
const adapter = require("../../../shared/games/engine-adapter.js")
const ui = require("../../../shared/ui.js")
const platform = require("../../../shared/platform.js")
const sudokuFeature = require("../../../shared/features/games/sudoku/browser.js")

/** 每章 10 关 */
const LEVELS_PER_CHAPTER = 10

/**
 * 各难度的难度系数（computeScore 的 level 参数）。
 *
 * 难度只在这里编码一次：基础分用固定基数（只表达完成度），
 * 难度差异全部由这个系数承担 —— 与 engine-adapter.js 的口径一致，
 * 不会出现「base 里算一遍难度、level 里再算一遍」的重复计难度。
 */
const DIFFICULTY_LEVEL = [1, 1.5, 2]

/**
 * 各难度的用时上限（毫秒）。
 *
 * 数独要一格一格推，难度越高耗时越长，所以上限随难度放宽：
 * 简单 10 分钟 / 中等 15 分钟 / 困难 20 分钟。
 * 超出的部分每秒扣 1 分 —— 扣的是「卡住不动」的收益，
 * 而不是认真思考的收益，所以给得比贪吃蛇、2048 都宽。
 */
const DIFFICULTY_TIME_CAP = [10 * 60 * 1000, 15 * 60 * 1000, 20 * 60 * 1000]

const PAGE = {
  data: {
    title: "数独",
    phase: "menu", // menu | play
    chapters: [],
    currentChapter: 0,
    currentLevel: 0,
    status: "ready", // ready | playing | won
    cells: [],
    cursorRow: 0,
    cursorCol: 0,
    selectedNumber: 1,
    emptyCount: 0,
    hintCount: 3,
    difficultyName: "",
    achievementToast: null
  },

  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    this.__game = null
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
    this.loadChapters()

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
  },

  onUnmount: function () {
    if (typeof this.__unsubscribe === "function") this.__unsubscribe()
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
      // 功能类默认停在章节菜单（phase="menu"），只有真在对局里才写 play；
      // 写死 play 会让章节/星级列表永不显示。
      phase: vm.status === "ready" ? "menu" : "play",
      status: vm.status,
      cells: (vm.cells || []).map(function (row) { return row.slice() }),
      cursorRow: vm.cursorRow,
      cursorCol: vm.cursorCol,
      selectedNumber: vm.selected,
      emptyCount: vm.emptyCount,
      hintCount: vm.hintCount,
      currentChapter: vm.chapter,
      currentLevel: vm.status === "ready" ? 0 : vm.level
    })
  },

  /** 挂功能类；取不到容器（如测试桩）时 features 为空 */
  __mountFeatures: function (root) {
    const box = this.__findFeatureBox(root)
    this.features = []
    if (!box) return
    const handle = sudokuFeature.mount(box, {
      chapters: this.state.chapters,
      onChanged: function (vm) {
        // 关卡进度存档：星级写回**真实**章节-关卡（写死 1,1 会让第 1 章第 1 关
        // 永久占住所有星，后面 9 关永远解锁不了）。
        if (vm && vm.won && vm.stars !== undefined) {
          const chapter = Number(vm.chapter) || 1
          const level = Number(vm.level) || 1
          gameStorage.setSudokuChapterStars(chapter, level, vm.stars)
          // 本章最后一关拿到星 → 解锁下一章（同源页面 onWin 的口径）
          if (level === LEVELS_PER_CHAPTER) gameStorage.unlockSudokuChapter(chapter + 1)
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
   * 渲染。
   * @param {object} state
   * @returns {object} DOM 节点
   */
  render: function (state) {
    if (this.features && this.features.length) {
      return ui.el("div", { id: "gm-feature-root" })
    }
    const self = this
    const children = [
      ui.pageHead({
        eyebrow: "数独",
        title: state.phase === "play" ? "第 " + state.currentLevel + " 关" : "挑一个章节",
        sub: state.phase === "play"
          ? (state.difficultyName || "简单") + " · 空格 " + (state.emptyCount || 0) + " · 提示 " + (state.hintCount || 0) + " 次"
          : "每章 10 关，拿到星数才能解锁下一章"
      })
    ]

    if (state.phase === "play") {
      children.push(this.renderBoard(state))
      children.push(ui.panel({ title: "数字", children: [this.renderKeypad(state)] }))
    } else {
      children.push(this.renderChapters(state))
    }

    if (state.achievementToast) {
      children.push(ui.panel({ title: "成就解锁", children: [ui.el("p", { text: state.achievementToast.title || "已解锁新成就" })] }))
    }
    return ui.el("div", { class: "games-page", id: "gm-feature-root" }, children.filter(Boolean))
  },

  /** 9x9 棋盘 */
  renderBoard: function (state) {
    const self = this
    const grid = ui.el("div", { class: "game-sudoku-grid" })
    ;(state.cells || []).forEach(function (cell) {
      const classes = ["game-sudoku-cell"]
      if (cell.isGiven) classes.push("fixed")
      if (cell.isConflict) classes.push("error")
      if (cell.row === state.cursorRow && cell.col === state.cursorCol) classes.push("selected")
      const button = ui.el("button", {
        class: classes.join(" "),
        text: cell.value ? String(cell.value) : ""
      })
      button.addEventListener("click", function () { self.onCellTap(cell.row, cell.col) })
      grid.appendChild(button)
    })

    const keypadPanel = ui.el("div", { class: "game-actions" }, [])
    const backButton = ui.el("button", { class: "game-btn", text: "返回章节" })
    backButton.addEventListener("click", function () { self.onBack() })
    keypadPanel.appendChild(backButton)

    const hintButton = ui.el("button", { class: "game-btn", text: "提示" })
    hintButton.addEventListener("click", function () { self.onHint() })
    keypadPanel.appendChild(hintButton)

    const eraseButton = ui.el("button", { class: "game-btn", text: "擦除" })
    eraseButton.addEventListener("click", function () { self.onErase() })
    keypadPanel.appendChild(eraseButton)

    return ui.panel({ title: "棋盘", children: [grid, keypadPanel] })
  },

  /** 1-9 数字键盘 */
  renderKeypad: function (state) {
    const self = this
    const keys = []
    for (let n = 1; n <= 9; n++) {
      const button = ui.el("button", { class: "game-dir", text: String(n) })
      button.addEventListener("click", function () { self.onNumberTap(n) })
      keys.push(button)
    }
    return ui.el("div", { class: "game-dirs game-keypad" }, keys)
  },

  /** 章节与关卡列表 */
  renderChapters: function (state) {
    const self = this
    const blocks = (state.chapters || []).map(function (ch) {
      const levelButtons = (ch.levels || []).map(function (lv) {
        const button = ui.el("button", {
          class: "game-dir",
          text: lv.stars > 0 ? String(lv.stars) + "★" : String(lv.id)
        })
        button.addEventListener("click", function () {
          self.onLevelTap(ch.id, lv.id, lv.unlocked)
        })
        return button
      })
      const head = ui.el("p", { class: "block-title", text: "第 " + ch.id + " 章 · " + ch.totalStars + "/" + ch.maxStars + " 星" + (ch.unlocked ? "" : "（未解锁）") })
      return ui.el("div", { class: "game-chapter" }, [head, ui.el("div", { class: "game-dirs" }, levelButtons)])
    })
    return blocks.length
      ? ui.panel({ title: "章节", children: blocks })
      : ui.panel({ children: [ui.empty("还没有章节数据", "刷新试试")] })
  },

  /** 加载章节与星数进度 */
  loadChapters: function () {
    let chapters = []
    try {
      const saved = gameStorage.getSudokuData()
      chapters = (saved.chapters || []).map(function (ch) {
        const starKeys = Object.keys(ch.stars || {})
        const total = starKeys.reduce(function (sum, k) { return sum + (ch.stars[k] || 0) }, 0)
        return {
          id: ch.id,
          unlocked: !!ch.unlocked,
          totalStars: total,
          maxStars: LEVELS_PER_CHAPTER * 3,
          levels: PAGE.buildLevels(ch)
        }
      })
    } catch (e) {
      chapters = []
    }
    this.setData({ chapters: chapters })
  },

  /** 生成该章节的 10 个关卡格子 */
  buildLevels: function (chapter) {
    const levels = []
    const stars = chapter.stars || {}
    for (let i = 0; i < LEVELS_PER_CHAPTER; i++) {
      const levelId = i + 1
      levels.push({
        id: levelId,
        stars: stars[levelId] || 0,
        // 未解锁的关卡：前一关拿到过星才开放
        unlocked: i === 0 || (stars[i] || 0) > 0
      })
    }
    return levels
  },

  /** 开始某一关 */
  onLevelTap: function (chapterId, level, unlocked) {
    const chapter = (this.state.chapters || []).filter(function (c) { return c.id === chapterId })[0]
    if (!chapter) return
    if (!chapter.unlocked) {
      platform.showToast({ title: "请先完成上一章节", icon: "none" })
      return
    }
    if (unlocked === false) {
      platform.showToast({ title: "请先完成前一关", icon: "none" })
      return
    }

    // 难度随关卡递进：1-3 简单 / 4-6 中等 / 7-10 困难
    const difficulty = level <= 3 ? 0 : level <= 6 ? 1 : 2
    // 新一局 = 新的 state 对象 → 结算闸门的标记自然失效
    this.__game = sudoku.createInitialState(difficulty)
    this.__difficulty = difficulty
    this.__startedAt = Date.now()
    this.__totalEmpty = this.countEmptyCells(this.__game)

    this.setData({
      phase: "play",
      status: "playing",
      currentChapter: chapterId,
      currentLevel: level,
      difficultyName: sudoku.SUDOKU_CONFIG.DIFFICULTIES[difficulty].name,
      cells: this.buildCells(),
      cursorRow: this.__game.cursorRow,
      cursorCol: this.__game.cursorCol,
      selectedNumber: this.__game.selectedNumber,
      emptyCount: this.__game.emptyCount,
      hintCount: this.__game.hintCount
    })
  },

  /**
   * 把 9x9 棋盘拍平成 81 个格子。
   * @returns {Array}
   */
  buildCells: function () {
    const cells = []
    if (!this.__game) return cells
    for (let r = 0; r < 9; r++) {
      for (let c = 0; c < 9; c++) {
        const cell = this.__game.board[r][c]
        cells.push({
          row: r,
          col: c,
          value: cell.value,
          isGiven: cell.isGiven,
          isConflict: cell.isConflict
        })
      }
    }
    return cells
  },

  /** 选择格子 */
  onCellTap: function (row, col) {
    if (this.state.status !== "playing" || !this.__game) return
    this.__game.cursorRow = row
    this.__game.cursorCol = col
    this.setData({ cursorRow: row, cursorCol: col })
  },

  /** 选择数字并填入 */
  onNumberTap: function (num) {
    if (this.state.status !== "playing" || !this.__game) return
    sudoku.selectNumber(this.__game, num)
    sudoku.placeNumber(this.__game, num)
    vibrate.trigger()
    this.syncState()
  },

  /** 擦除 */
  onErase: function () {
    if (this.state.status !== "playing" || !this.__game) return
    sudoku.eraseCell(this.__game)
    this.syncState()
  },

  /** 提示 */
  onHint: function () {
    if (this.state.status !== "playing" || !this.__game) return
    const ok = sudoku.hint(this.__game)
    if (!ok) {
      platform.showToast({ title: "提示次数已用完", icon: "none" })
      return
    }
    this.syncState()
  },

  /** 同步引擎状态到视图 */
  syncState: function () {
    this.setData({
      cells: this.buildCells(),
      emptyCount: this.__game.emptyCount,
      hintCount: this.__game.hintCount,
      cursorRow: this.__game.cursorRow,
      cursorCol: this.__game.cursorCol
    })
    if (this.__game.isGameOver) this.onWin()
  },

  /** 通关结算：按剩余提示次数评星 */
  onWin: function () {
    // 幂等守卫：同一关只结算一次。
    // 不挡住就会一局写多条成绩 —— 排行榜出现重复行、plays 虚高。
    if (!adapter.claimSettlement(this.__game)) return

    this.setData({ status: "won" })

    const stars = this.calcStars()
    gameStorage.setSudokuChapterStars(this.state.currentChapter, this.state.currentLevel, stars)
    achievements.evaluate({ type: "sudoku.complete", hintCount: this.__game.hintCount })
    this.saveResult()

    // 本章最后一关拿到星 → 解锁下一章
    if (this.state.currentLevel === LEVELS_PER_CHAPTER) {
      gameStorage.unlockSudokuChapter(this.state.currentChapter + 1)
    }

    this.loadChapters()
    platform.vibrateShort({ type: "medium" })
  },

  /**
   * 数一数棋盘上还剩几个空格（value === 0）。
   *
   * 不用 state.emptyCount —— 引擎的 placeNumber 不更新它，
   * 只有 hint 会减 1，它反映的是「提示填了几格」而不是「填了几格」。
   *
   * @param {object} state
   * @returns {number}
   */
  countEmptyCells: function (state) {
    if (!state || !state.board) return 0
    let n = 0
    for (let r = 0; r < state.board.length; r++) {
      const row = state.board[r]
      if (!row) continue
      for (let c = 0; c < row.length; c++) {
        if (!row[c] || row[c].value === 0) n++
      }
    }
    return n
  },

  /**
   * 记录本局成绩。
   *
   * 基础分 base 只表达「完成度」：固定基数 100 × (1 + 0.5 × 填对比例)，
   * 满盘完成是 150 分。这个基数与游戏难度无关，
   * 因此不同难度之间 base 可比。
   *
   * 难度系数 level 由 DIFFICULTY_LEVEL 给：简单 1 / 中等 1.5 / 困难 2，
   * 乘在 base 上 —— 难度只在 level 这一处编码一次，不重复计算。
   *
   * 提示惩罚交给统一计分 computeScore 处理，这里不重复扣。
   *
   * @returns {Promise<object>}
   */
  saveResult: function () {
    const api = this.api || require("../../../shared/games/api.js")
    const { computeScore } = require("../../../shared/games/scoring.js")
    const durationMs = Date.now() - (this.__startedAt || Date.now())
    const difficulty = Math.max(0, Math.min(2, this.__difficulty || 0))
    // 难度系数：简单 1 / 中等 1.5 / 困难 2
    const level = DIFFICULTY_LEVEL[difficulty]
    // 提示次数：初始 3 次，每用一次减 1 → 用掉的次数 = 3 - 剩余
    const usedHints = Math.max(0, 3 - (this.__game ? this.__game.hintCount : 0))
    const totalEmpty = Math.max(1, this.__totalEmpty || 1)
    const leftEmpty = this.countEmptyCells(this.__game)
    const filled = Math.max(0, Math.min(1, (totalEmpty - leftEmpty) / totalEmpty))
    // 固定基数 100，只表达完成度（难度不在这里重复计）
    const base = 100 * (1 + 0.5 * filled)
    const final = computeScore({
      base: base,
      level: level,
      durationMs: durationMs,
      timeCap: DIFFICULTY_TIME_CAP[difficulty],
      hints: usedHints,
      penaltyPerHint: 10
    })
    return api.saveScore({
      game: "sudoku",
      score: final,
      durationMs: durationMs,
      // level 记难度编号（0 简单 / 1 中等 / 2 困难）——
      // 难度系数（1 / 1.5 / 2）只是计分用的倍率，不是「等级」，
      // 写进 level 会让排行榜显示成「等级 1.5」，用户看不懂。
      // 系数另存到 detail.difficultyFactor，只作审计留痕：
      // 页面不消费它（level 列的老数据是系数语义，真实难度无法从它反推，
      // 详见 pages/common.js 里 SUDOKU_AMBIGUOUS_LEVEL 的说明）。
      level: difficulty,
      // 用掉的提示次数写进 hints，可审计
      hints: usedHints,
      detail: { difficulty: difficulty, difficultyFactor: level, won: true }
    }).then(function (r) {
      if (r.isBest) {
        platform.showToast({ title: "新纪录！" + final + " 分", icon: "success" })
      }
      return r
    }).catch(function () {
      // 写库失败不打断游戏
    })
  },

  /** 星级：0 次提示 3 星，1 次 2 星，2 次以上 1 星 */
  calcStars: function () {
    if (!this.__game) return 1
    if (this.__game.hintCount >= 3) return 3
    if (this.__game.hintCount >= 2) return 2
    return 1
  },

  /** 返回章节列表 */
  onBack: function () {
    this.setData({ phase: "menu", currentLevel: 0 })
    this.loadChapters()
  }
}

if (typeof global !== "undefined" && typeof global.__GAMES_PAGE__ === "function") global.__GAMES_PAGE__(PAGE)

module.exports = PAGE
