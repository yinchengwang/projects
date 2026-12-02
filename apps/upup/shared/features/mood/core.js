"use strict"
/**
 * mood/core.js —— 心情打卡逻辑核（零 DOM）
 *
 * 原有的 5 级心情来自 constants.MOOD_LEVELS；存储走 workbench 的 mood 域，
 * 可注入（小程序侧换成 wx 存储适配）。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const dateUtil = require("../../core/date.js")

/**
 * 创建心情逻辑核。
 * @param {{store?: object}} [opts] store 省略时用 shared/workbench/stores.js 的 mood
 * @returns {{view: Function, set: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.mood
  const state = { today: dateUtil.todayStr() }

  function view () {
    const today = store.getByDate(state.today)
    const current = today ? Number(today.level) : 0
    return {
      title: "此刻心情 · " + (current ? constants.moodLevel(current).label : "未记录"),
      current: current,
      levels: constants.MOOD_LEVELS.map(function (m) {
        return {
          level: m.level,
          label: m.emoji + " " + m.label,
          color: m.color,
          active: m.level === current
        }
      })
    }
  }

  function set (level) {
    store.upsertToday({ level: level, tags: [] })
    return view()
  }

  return { view: view, set: set, state: state }
}

module.exports = { create: create }
