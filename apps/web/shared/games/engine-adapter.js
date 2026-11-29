"use strict"
/**
 * engine-adapter.js —— 把现有 4 个引擎包成统一契约
 *
 * 现有引擎各有各的导出（snake 导出 7 个函数、match3 导出 30+ 个），
 * 没有统一契约。新的 13 个引擎按统一契约写；旧的走这里包一层。
 *
 * 统一契约：
 *   init(opts)       → { state }
 *   move(state, act) → { state, events }
 *   tick(state, dt)  → { state, events }
 *   score(state)     → number
 *   isOver(state)    → boolean
 *   isWin(state)     → boolean
 *
 * ============================ 契约语义 ============================
 *
 * **isOver vs isWin —— 两者绝不等价，下游不要混用**
 *
 *   isOver(state) = 「本局已结束」（可能是失败）
 *   isWin(state)  = 「本局达成胜利」
 *
 * 也就是说 isOver 为 true 时，isWin 可能为 true（赢了）也可能为 false（输了）。
 * 下游若把 isOver 理解成「本局成功结束」就会误记 —— 失败局也会被当成通关局入库。
 *
 * 逐个游戏的判定：
 *
 *   snake     isOver = state.isGameOver（撞墙 / 撞自己）
 *             isWin  = 恒 false —— 贪吃蛇没有胜利条件，撞墙就是输
 *
 *   game2048  isOver = state.isGameOver（棋盘塞满，无法再移动）
 *             isWin  = state.hasWon（合成过 2048 那一格）
 *             注意：hasWon 与 isGameOver 可以同时为 true（合成 2048 后又塞满），
 *             也可以 hasWon 为 true 而 isGameOver 为 false（还能继续玩）
 *
 *   sudoku    isOver = state.isGameOver（棋盘填满）
 *             isWin  = state.isGameOver —— 数独只有「填满」一种结束方式，结束即胜利
 *
 *   match3    isOver = state.status 是 "won" 或 "lost"
 *             isWin  = state.status === "won"
 *             三消分胜负两种结局：「won」通关、「lost」失败（步数用尽 / 蜗牛落出棋盘）
 *
 * ============================ 事件语义 ============================
 *
 * events 只在**状态跃迁的那一刻**发一次（见「事件去重」一节），
 * 收到 complete / gameOver 事件就可以安全地写成绩 —— 同一局不会写多条。
 *
 * 事件类型：
 *   snake.gameOver      贪吃蛇撞墙 / 撞自己
 *   game2048.merge      2048 合并出一格（tileValue = 合并后的数字）
 *   game2048.win        2048 合成出 2048 那一格
 *   game2048.gameOver   2048 棋盘塞满
 *   sudoku.complete     数独填满
 *   match3.complete     三消本局结束（won / lost）
 *
 * ============================ 各游戏的已知差异 ============================
 *
 * **tick(state, dt) 的 dt 被忽略**
 *   统一契约的 tick 暗示「按时间推进」，但 snake 的 tick 是「推进一帧」——
 *   它不吃 dt，节奏由 state.speed（毫秒间隔，初值 150）控制，
 *   由页面层 setInterval(..., state.speed) 驱动。
 *   其它三个引擎的 tick 本来就是空操作。
 *
 * **match3 的 move 只做原子交换，不推进回合**
 *   match3 的 move 只调用引擎的 doSwap —— 也就是交换两格，仅此而已。
 *   score / moves / status 都不会自动推进：
 *     · score  不变（计分在页面层的 calculateScore 里）
 *     · moves  不减（扣步数在页面层）
 *     · status 不变（判胜负在页面层）
 *   完整的回合是「消除 → 下落 → 判胜负 → 扣步数」，
 *   这套流程写在页面层 web/games/pages/match3.js 里，引擎只提供原子操作，没有 step 导出。
 *   **第 7 / 8 任务不要依赖 match3 适配器的事件**（match3.complete 几乎不会自然触发），
 *   结算请直接读 state.score / state.stars / state.status。
 *   适配器不在这里补一套回合结算逻辑 —— 那等于把页面逻辑复制到 shared 层。
 *
 * **非法输入的处理**
 *   适配器是契约入口，对非法输入统一抛 **AdapterError**（带 code 与 details），
 *   而不是让引擎抛裸 TypeError（页面层难以区分「非法操作」与「真 bug」）：
 *     · snake 非法 dir         → code "INVALID_DIR"
 *     · match3 非法交换坐标     → code "INVALID_SWAP"
 *   这两个都属于「调用方传错了」，属于契约边界，不该静默忽略。
 */

const snake = require("./snake.js")
const game2048 = require("./game2048.js")
const sudoku = require("./sudoku.js")
const match3 = require("./match3.js")

/**
 * 契约边界的受控错误。
 * 非法输入抛这个，而不是裸 TypeError —— 页面层能靠 code 分支处理。
 */
class AdapterError extends Error {
  /**
   * @param {string} code 机器可读的错误码
   * @param {string} message 人类可读的信息
   * @param {object} [details] 附加信息
   */
  constructor (code, message, details) {
    super(message)
    this.name = "AdapterError"
    this.code = code
    this.details = details || {}
  }
}

/**
 * 空事件。
 * @returns {Array<object>}
 */
function noEvents () { return [] }

/**
 * 三消是否已结束。
 * match3 的 state 里没有 completed 字段，结束状态写在 status 上
 * （playing | won | lost）；关卡页也是这样判的。
 * @param {object} state
 * @returns {boolean}
 */
function isMatch3Over (state) {
  return state.status === "won" || state.status === "lost"
}

/**
 * 事件去重的标记键。
 *
 * 为什么把「上次是否已结束」记在 state 上，而不是记在适配器的闭包里：
 *   适配器是无状态的 —— move(state, action) 传进 state、返回 state。
 *   如果把去重状态存在闭包里，同一个 state 被 move 两次会拿到不同结果
 *   （第一次发事件、第二次不发），行为取决于调用顺序，不可取。
 *   state 本来就是引擎自己的对象（引擎全部原地改 state），
 *   在上面挂一个标记是最贴合现状的做法，也保证「同一局只写一条成绩」。
 *
 * @param {object} state
 * @returns {boolean} 上一次调用时本局是否已结束
 */
function wasOver (state) {
  return !!state.__adapterWasOver
}

/**
 * 记下「本局已结束」。
 * @param {object} state
 * @param {boolean} over
 */
function markOver (state, over) {
  state.__adapterWasOver = !!over
}

/**
 * 跃迁判定：从「未结束」变成「已结束」的那一刻为 true。
 *
 * 这是事件去重的唯一入口 —— 所有结束类事件都从这里过，
 * 保证同一局只会发一次 complete / gameOver。
 *
 * @param {object} state
 * @param {boolean} over 当前是否已结束
 * @returns {boolean} 是否刚刚跃迁到「已结束」
 */
function justOver (state, over) {
  const prev = wasOver(state)
  markOver(state, over)
  return over && !prev
}

/**
 * 数一数数独棋盘上还剩几个空格（value === 0）。
 *
 * 不用 state.emptyCount —— 引擎的 placeNumber 不更新它，
 * 只有 hint 会减 1，它反映的是「提示填了几格」而不是「填了几格」。
 *
 * @param {object} state
 * @returns {number}
 */
function countEmptyCells (state) {
  const board = state && state.board
  if (!board || !board.length) return 0
  let n = 0
  for (let r = 0; r < board.length; r++) {
    const row = board[r]
    if (!row) continue
    for (let c = 0; c < row.length; c++) {
      if (!row[c] || row[c].value === 0) n++
    }
  }
  return n
}

/**
 * 取适配器。
 * @param {string} game
 * @returns {object}
 */
function getAdapter (game) {
  const a = ADAPTERS[game]
  if (!a) throw new Error("没有这个游戏的适配器：" + game)
  return a
}

/**
 * 结算闸门 —— 同一局只放行一次结算。
 *
 * ---------------------------------------------------------------
 * 为什么需要它
 * ---------------------------------------------------------------
 * 一局结束时页面要写一条成绩。结算入口可能被**重复触发**：
 *   - 2048 达成胜利后「结束本局」按钮可以反复点；
 *   - 页面自己的结算方法可能被重复调用（渲染重入、定时器与手动同时触发）。
 * 不加闸门就会一局写多条成绩：
 * 排行榜出现重复行、plays 虚高、名次错乱 —— 直接伤害「排行榜」这个核心功能。
 *
 * ---------------------------------------------------------------
 * 为什么标记记在 state 上
 * ---------------------------------------------------------------
 * 与事件去重（justOver）同一套理由：适配器是无状态的，
 * 状态放闭包里会让「同一个 state 结算两次」的结果取决于调用顺序。
 * 记在 state 上 → 同一局的 state 只会放行一次；
 * 换一局（新的 state 对象）标记自然失效。
 *
 * ---------------------------------------------------------------
 * 与 justOver 的关系
 * ---------------------------------------------------------------
 * justOver 记的是「本局已结束」（用于结束事件的去重），
 * 本闸门记的是「本局已结算」（用于写成绩的去重）——
 * 两者是**不同的语义**，用不同的键，互不干扰：
 * 页面先判「结束」再判「结算」，顺序对了才不会漏写。
 *
 * @param {object} state 本局的引擎状态
 * @returns {boolean} true = 本次可以结算；false = 本局已结算过，跳过
 */
function claimSettlement (state) {
  if (!state) return false
  if (state.__adapterSettled) return false
  state.__adapterSettled = true
  return true
}

/**
 * 本局是否已经结算过。
 * @param {object} state
 * @returns {boolean}
 */
function isSettled (state) {
  return !!(state && state.__adapterSettled)
}

/** 4 个旧引擎的适配器 */
const ADAPTERS = {
  snake: {
    init: function () {
      // createInitialState() 无参；tick(state) 无 dt 参数，原地改 state
      return { state: snake.createInitialState() }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "setDirection") {
        // 方向白名单：0=上 1=右 2=下 3=左（snake.Direction）
        // 不校验会静默写入 undefined / 越界值，之后 tick 里
        // DIR_VECTORS[dir] 为 undefined → newHead 全 NaN → 蛇凭空消失而不结束。
        const dir = act.dir
        if (!isSnakeDirection(dir)) {
          throw new AdapterError(
            "INVALID_DIR",
            "贪吃蛇方向非法：" + String(dir),
            { dir: dir, allowed: [0, 1, 2, 3] }
          )
        }
        // setDirection(state, newDir) 返回 undefined —— 原地改 state
        snake.setDirection(state, dir)
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state, dt) {
      // dt 被忽略：snake 的 tick 是「推进一帧」不吃 dt，
      // 节奏由 state.speed（毫秒间隔，初值 150）控制，
      // 由页面层 setInterval(..., state.speed) 驱动。
      // tick(state) 返回 undefined —— 原地改 state
      snake.tick(state)
      const events = []
      // 只在「未结束 → 已结束」那一刻发一次
      if (justOver(state, !!state.isGameOver)) {
        events.push({ type: "snake.gameOver", score: state.score || 0 })
      }
      return { state: state, events: events }
    },
    score: function (state) { return Number(state.score) || 0 },
    isOver: function (state) { return !!state.isGameOver },
    // 贪吃蛇没有胜利条件，撞墙 / 撞自己就是输
    isWin: function () { return false }
  },

  game2048: {
    init: function () {
      return { state: game2048.createInitialState(0) }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "move") {
        // move(state, direction) 返回 {moved, mergedTile}，state 原地改
        const result = game2048.move(state, act.dir)
        const events = []
        if (result && result.mergedTile) {
          events.push({ type: "game2048.merge", tileValue: result.mergedTile })
        }
        // hasWon 由引擎在 settle 里置位（合成出 2048 那一格）。
        // 引擎本身没有胜利事件，这里按「状态跃迁」补一个通知事件。
        if (justWon(state)) {
          events.push({ type: "game2048.win", tileValue: 2048 })
        }
        if (justOver(state, !!state.isGameOver)) {
          events.push({ type: "game2048.gameOver", score: state.score || 0 })
        }
        return { state: state, events: events }
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    // state.isGameOver 才是「不能动了」的标志，keepGoing 是「还能继续操作」
    isOver: function (state) { return !!state.isGameOver },
    // 引擎唯一的胜利信号：合成出 2048 那一格时置 hasWon
    isWin: function (state) { return !!state.hasWon }
  },

  sudoku: {
    init: function (opts) {
      const o = opts || {}
      // createInitialState(difficulty)
      // 注意：difficulty 是 0/1/2，0 是合法的「简单」，
      // 不能用 || 取默认（0 会被当成假值），否则简单难度永远取不到。
      let difficulty = o.difficulty
      if (difficulty === undefined || difficulty === null) difficulty = o.chapter
      if (difficulty === undefined || difficulty === null) difficulty = 1
      const state = sudoku.createInitialState(difficulty)
      // 记下初始空格数 —— 分数的完成度要用它算分母
      state.__adapterTotalEmpty = state.emptyCount
      return { state: state }
    },
    move: function (state, action) {
      const act = action || {}
      let next = state
      if (act.type === "placeNumber") {
        // placeNumber(state, num) —— 在光标处放，不是指定坐标；原地改
        sudoku.placeNumber(state, act.num)
        next = state
      } else if (act.type === "eraseCell") {
        sudoku.eraseCell(state)
        next = state
      } else if (act.type === "hint") {
        sudoku.hint(state)
        next = state
      } else if (act.type === "selectNumber") {
        sudoku.selectNumber(state, act.num)
        next = state
      }
      const events = []
      // 只在「未结束 → 已结束」那一刻发一次
      if (justOver(next, !!next.isGameOver)) {
        events.push({ type: "sudoku.complete", hintCount: next.hintCount || 0 })
      }
      return { state: next, events: events }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    /**
     * 数独的分数。
     *
     * 数独引擎的 state 里**没有 score 字段**（实测字段只有
     * board / solution / cursorRow / cursorCol / difficulty / emptyCount /
     * isGameOver / selectedNumber / hintCount），所以这里不能用 state.score。
     *
     * 折算公式（只算「基础分」，不含提示惩罚）：
     *
     *   base = 难度基数 × 完成度
     *   难度基数 = 100 / 200 / 300（对应 difficulty 0 简单 / 1 中等 / 2 困难）
     *   完成度   = 1 + 填对比例 × 0.5
     *   填对比例 = (初始空格数 − 当前空格数) / 初始空格数，取值 0 ~ 1
     *
     *   即：base = 难度基数 × (1 + 0.5 × 填对比例)
     *
     * 全部自己填对 → 1 倍基数；空格全填满 → 1.5 倍基数。
     *
     * **空格数直接数棋盘**：state.emptyCount 不可靠 ——
     * 引擎的 placeNumber 不更新 emptyCount，只有 hint 会把它减 1，
     * 所以 emptyCount 实际反映的是「提示填了几格」而不是「填了几格」。
     * 数 board 里 value === 0 的格子才是真的剩余空格。
     * 初始空格数在 init 时记在 state.__adapterTotalEmpty 上（作分母）。
     *
     * **不含提示惩罚**：hintCount 是统一计分公式
     * 「基础分 × 难度系数 − 提示惩罚」里提示惩罚的来源，
     * 由 computeScore({ hints }) 统一处理，适配器不重复扣，
     * 否则第 8 任务会扣两次。
     *
     * 难度系数（computeScore 的 level 参数）也应与 difficulty 对应：
     * 简单 1 / 中等 1.5 / 困难 2。适配器只提供 base，不越界提供 level。
     *
     * @param {object} state
     * @returns {number}
     */
    score: function (state) {
      const difficulty = Math.max(0, Math.min(2, Number(state.difficulty) || 0))
      const baseByDifficulty = [100, 200, 300]
      const totalEmpty = Math.max(1, Number(state.__adapterTotalEmpty) || countEmptyCells(state))
      const leftEmpty = countEmptyCells(state)
      // 填对比例：0 ~ 1（填得越多越高）
      const filled = Math.max(0, Math.min(1, (totalEmpty - leftEmpty) / totalEmpty))
      const base = baseByDifficulty[difficulty] * (1 + 0.5 * filled)
      return Math.max(0, Math.round(base))
    },
    isOver: function (state) { return !!state.isGameOver },
    // 数独只有「填满」一种结束方式，结束即胜利
    isWin: function (state) { return !!state.isGameOver }
  },

  match3: {
    init: function (opts) {
      const o = opts || {}
      // createGameState(level, earnedStars, unlockedChapters)
      // 参数名与引擎语义对齐：earnedStars 是「累计评星」，
      // 与 state.stars（本关评星）是两回事，别混用。
      // 兼容旧的 opts.stars / opts.unlocked 写法（等同 earnedStars / unlockedChapters）。
      const earnedStars = o.earnedStars || o.stars || {}
      const unlockedChapters = o.unlockedChapters || o.unlocked || undefined
      return {
        state: match3.createGameState(o.level || 1, earnedStars, unlockedChapters)
      }
    },
    move: function (state, action) {
      const act = action || {}
      if (act.type === "swap" && act.pos1 && act.pos2) {
        // doSwap(board, pos1, pos2) —— pos 是 "row,col" 字符串
        // 交换前先判合法性：引擎的 isValidSwap 自己也会越界抛
        // TypeError，所以先做自己的越界防护，再交给 isValidSwap 判相邻。
        assertSwapInBounds(state.board, act.pos1, act.pos2)
        if (!match3.isValidSwap(state.board, act.pos1, act.pos2)) {
          throw new AdapterError(
            "INVALID_SWAP",
            "三消交换不合法：" + act.pos1 + " ↔ " + act.pos2,
            { pos1: act.pos1, pos2: act.pos2 }
          )
        }
        match3.doSwap(state.board, act.pos1, act.pos2)
        const events = []
        // 只在「未结束 → 已结束」那一刻发一次
        if (justOver(state, isMatch3Over(state))) {
          events.push({ type: "match3.complete", stars: state.stars || 0 })
        }
        return { state: state, events: events }
      }
      return { state: state, events: noEvents() }
    },
    tick: function (state) {
      return { state: state, events: noEvents() }
    },
    score: function (state) { return Number(state.score) || 0 },
    // match3 的 state 没有 completed 字段，结束状态是 status（playing | won | lost）
    isOver: function (state) { return isMatch3Over(state) },
    isWin: function (state) { return state.status === "won" }
  }
}

/**
 * 方向是否合法（snake.Direction：0 上 / 1 右 / 2 下 / 3 左）。
 * @param {*} dir
 * @returns {boolean}
 */
function isSnakeDirection (dir) {
  return dir === 0 || dir === 1 || dir === 2 || dir === 3
}

/**
 * 2048 是否刚刚达成胜利（hasWon 由 false 变 true）。
 * @param {object} state
 * @returns {boolean}
 */
function justWon (state) {
  const prev = !!state.__adapterWasWon
  state.__adapterWasWon = !!state.hasWon
  return !!state.hasWon && !prev
}

/**
 * 两个坐标是否都在棋盘范围内。
 * 引擎的 isValidSwap 直接读 board[r][c]，越界会抛裸 TypeError，
 * 所以必须在调它之前自己挡一道。
 * @param {number[][]} board
 * @param {string} pos1 "row,col"
 * @param {string} pos2 "row,col"
 */
function assertSwapInBounds (board, pos1, pos2) {
  const rows = board.length
  const cols = rows > 0 ? board[0].length : 0
  ;[pos1, pos2].forEach(function (pos) {
    const parts = String(pos).split(",").map(Number)
    const r = parts[0]
    const c = parts[1]
    const ok = parts.length === 2 &&
      Number.isInteger(r) && Number.isInteger(c) &&
      r >= 0 && r < rows && c >= 0 && c < cols
    if (!ok) {
      throw new AdapterError(
        "INVALID_SWAP",
        "三消坐标越界：" + String(pos),
        { pos: pos, rows: rows, cols: cols }
      )
    }
  })
}

module.exports = {
  ADAPTERS: ADAPTERS,
  getAdapter: getAdapter,
  AdapterError: AdapterError,
  claimSettlement: claimSettlement,
  isSettled: isSettled
}
