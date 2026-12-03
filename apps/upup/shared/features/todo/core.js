"use strict"
/**
 * todo/core.js —— 待办逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 todos 域，可注入替身：
 *   - 浏览器：默认用真实 stores.todos（走 localStorage / 远端镜像）
 *   - 小程序：注入基于 wx.setStorageSync 的适配对象
 *   - 测试：注入 tests/features/helpers/fakes.js 的内存替身
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")

const PRIORITY_ORDER = ["high", "med", "low"]

/**
 * 创建待办逻辑核。
 * @param {{store?: object, visible?: number}} [opts]
 *        store 省略时用 shared/workbench/stores.js 的 todos
 * @returns {{view: Function, toggle: Function, cyclePriority: Function,
 *            add: Function, toggleAll: Function, setShowAll: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.todos
  const state = { visible: options.visible || 3, showAll: false }

  /** 纯数据 → 视图模型（不含 DOM） */
  function view () {
    const all = store.getAll()
    const open = store.getOpen()
    const shown = state.showAll ? all : all.slice(0, state.visible)
    return {
      title: "今日待办 · " + open.length + " 项未完成",
      openCount: open.length,
      totalCount: all.length,
      moreCount: Math.max(0, all.length - state.visible),
      showAll: state.showAll,
      items: shown.map(function (item) {
        const p = constants.priority(item.priority)
        return {
          id: item.id,
          title: item.title,
          done: !!item.done,
          priorityKey: item.priority,
          priorityLabel: p.label,
          priorityColor: p.color
        }
      })
    }
  }

  function toggle (id) { store.toggle(id); return view() }

  function cyclePriority (id) {
    const item = store.find(id)
    if (!item) return view()
    const next = PRIORITY_ORDER[(PRIORITY_ORDER.indexOf(item.priority) + 1) % PRIORITY_ORDER.length]
    store.update(id, { priority: next })
    return view()
  }

  function add (title, extra) {
    const text = String(title || "").trim()
    if (!text) return view()
    store.add(Object.assign({
      title: text, done: false, priority: "med", category: "work"
    }, extra || {}))
    return view()
  }

  function toggleAll () { state.showAll = !state.showAll; return view() }

  /** 显式设置展开态（browser 新增待办后要展开，不要直接改 core.state） */
  function setShowAll (flag) { state.showAll = !!flag; return view() }

  return {
    view: view, toggle: toggle, cyclePriority: cyclePriority, add: add,
    toggleAll: toggleAll, setShowAll: setShowAll, state: state
  }
}

module.exports = { create: create }
