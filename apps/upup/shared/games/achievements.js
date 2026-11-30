/**
 * achievements.js —— 成就规则引擎
 *
 * 游戏事件触发一组规则，命中即解锁成就并广播给订阅者。
 *
 * 成就同时写进数据库（排行榜页要显示成就数）。
 * 数据库写失败不影响解锁 —— 本地存储是真相，数据库只是副本。
 *
 * 但「数据库只是副本」不等于「数据库写失败就永远不管」：
 * 首页成就墙的**解锁状态**读的是数据库（成就数、点亮与否都看它），
 * 所以副本缺一条，用户看到的就是「这个成就永远不亮」。
 * 因此写库放在 evaluate 的循环里、每次命中都补写一次（写库幂等），
 * 让「写库失败」可以自愈。
 */

const storage = require('./storage.js')

/**
 * 可选的 api 注入（shared/games/api.js）。
 *
 * 由页面在启动时调 setApi 注入。没注入就只写本地，不报错。
 * @type {object|null}
 */
let apiClient = null

/**
 * 注入 api 客户端（页面启动时调用）。
 * @param {object} api shared/games/api.js
 */
function setApi (api) {
  apiClient = api || null
}

/**
 * 把解锁的成就同步到数据库。
 *
 * 失败静默 —— 成就解锁是本地行为，数据库写不进去不该打断游戏。
 * 但静默不等于「算了」：下次同一规则再命中时会**再补写一次**（见 evaluate），
 * 写库是幂等的（服务端先查后插），所以补写不会产生重复记录。
 * 这样「写库失败一次 → 成就永远不亮」的坑就自愈了。
 * @param {string} id 成就 id
 */
function syncToDatabase (id) {
  if (!apiClient || typeof apiClient.unlockAchievement !== "function") return
  try {
    Promise.resolve(apiClient.unlockAchievement(id)).catch(function () {
      // 写库失败不影响本地解锁 —— 下次命中同一规则时会再补写
    })
  } catch (e) {
    // 同上
  }
}

/** 成就元数据表 */
const ACHIEVEMENT_META = {
  snake_first_blood: { name: '初尝血腥', desc: '贪吃蛇首次得分达到 10', emoji: '🩸' },
  snake_score_100: { name: '贪吃大师', desc: '贪吃蛇单局得分达到 100', emoji: '🐍' },
  sudoku_first_clear: { name: '初次通关', desc: '完成任意一局数独', emoji: '🎯' },
  sudoku_no_hint: { name: '自有洞察', desc: '不使用提示完成数独', emoji: '🧠' },
  game2048_reach_2048: { name: '2048 达成', desc: '合成出 2048 方块', emoji: '🔢' },
  game2048_reach_4096: { name: '数值狂人', desc: '合成出 4096 方块', emoji: '🚀' },
  match3_first_clear: { name: '初次通关', desc: '完成任意一关消消乐', emoji: '💎' },
  match3_three_stars: { name: '完美三星', desc: '消消乐获得三星评价', emoji: '⭐' }
}

/** 全部成就 id 列表 */
const ALL_IDS = Object.keys(ACHIEVEMENT_META)

const subscribers = new Set()

/**
 * 订阅解锁事件
 * @returns {function} 取消订阅函数
 */
function subscribe (fn) {
  subscribers.add(fn)
  return () => subscribers.delete(fn)
}

/** 广播（单个订阅者异常不影响其他） */
function emit (achievement) {
  subscribers.forEach(fn => {
    try {
      fn(achievement)
    } catch (err) {
      console.error('[achievements] 订阅者异常:', err)
    }
  })
}

/** 成就规则表 */
const RULES = [
  { id: 'snake_first_blood', test: e => e.type === 'snake.eat' && e.score >= 10 },
  { id: 'snake_score_100', test: e => e.type === 'snake.gameOver' && e.score >= 100 },
  { id: 'sudoku_first_clear', test: e => e.type === 'sudoku.complete' },
  { id: 'sudoku_no_hint', test: e => e.type === 'sudoku.complete' && e.hintCount === 0 },
  { id: 'game2048_reach_2048', test: e => e.type === 'game2048.merge' && e.tileValue >= 2048 },
  { id: 'game2048_reach_4096', test: e => e.type === 'game2048.merge' && e.tileValue >= 4096 },
  { id: 'match3_first_clear', test: e => e.type === 'match3.complete' },
  { id: 'match3_three_stars', test: e => e.type === 'match3.complete' && e.stars === 3 }
]

/**
 * 触发一次事件评估
 * @param {object} event 游戏事件
 * @returns {object[]} 本次新解锁的成就
 */
function evaluate (event) {
  const unlocked = []

  for (let i = 0; i < RULES.length; i++) {
    const rule = RULES[i]
    if (!rule.test(event)) continue
    const achievement = storage.unlockAchievement(rule.id)
    // 补写数据库放在 if 之外：**每次命中规则都写一次**。
    //
    // 放在 if (achievement) 里面的话，storage.unlockAchievement 是幂等的
    // （本地已解锁就返回 null）→ 第二次命中时 achievement 为 null → 不再写库。
    // 那么「第一次写库失败（DB 短暂不可用 / 磁盘满 / 服务重启）」之后，
    // 这个成就就永远停在「本地有、DB 无」的状态：
    // 首页的解锁名单只读 DB → 成就墙上永远不亮、解锁数永远少 1，
    // 而且无重试、无补写、无告警。
    //
    // 写库本身是幂等的（服务端 unlockAchievement 先查后插），
    // 所以重复写不会产生重复记录 —— 补写是安全的。
    syncToDatabase(rule.id)
    if (achievement) {
      const meta = ACHIEVEMENT_META[rule.id] || { name: rule.id, desc: '', emoji: '🏆' }
      const full = Object.assign({}, achievement, meta)
      unlocked.push(full)
      emit(full)
    }
  }

  // 贪吃蛇每吃一个食物累计 +10 分进度
  if (event.type === 'snake.eat') {
    storage.recordAchievementProgress('snake_score_100', 10)
  }

  return unlocked
}

/** 成就列表（含解锁状态），供成就墙展示 */
function getAchievementList () {
  const data = storage.getAchievements()
  const progress = data.progress || {}
  const unlockedMap = {}
  data.unlocked.forEach(a => { unlockedMap[a.id] = a.unlockedAt })

  return ALL_IDS.map(id => {
    const meta = ACHIEVEMENT_META[id]
    return {
      id,
      name: meta.name,
      desc: meta.desc,
      emoji: meta.emoji,
      unlocked: !!unlockedMap[id],
      unlockedAt: unlockedMap[id] || 0,
      progress: progress[id] || 0
    }
  })
}

/** 仅供测试：清空订阅者 */
function resetSubscribers () {
  subscribers.clear()
}

module.exports = {
  ACHIEVEMENT_META,
  ALL_IDS,
  subscribe,
  evaluate,
  getAchievementList,
  setApi,
  resetSubscribers
}