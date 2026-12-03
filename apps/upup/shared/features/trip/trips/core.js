"use strict"
/**
 * trip/trips/core.js —— 足迹列表逻辑核（零 DOM）
 *
 * 数据来自 shared/trip/store.js，按真实方法 listSync / remove 取数。
 * store 必须注入（浏览器由页面注入真实 store，测试注入内存替身）。
 * 真实 listSync 已按 date 倒序、同日按 createdAt 倒序排好；
 * 这里再排一次是为了让注入的替身也遵守同一口径（core 不做持久化、不碰照片）。
 */

const format = require("../../../trip/format.js")

/**
 * 创建足迹列表逻辑核。
 * @param {{store: object}} opts store 必须提供 listSync() 与 remove(id)
 * @returns {{view: Function, remove: Function}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store
  if (!store || typeof store.listSync !== "function") throw new Error("trips 核心需要注入 store")

  /** 按日期倒序、同日按创建时间倒序（与真实 store.listSync 一致） */
  function sorted () {
    return store.listSync().slice().sort(function (a, b) {
      if (a.date !== b.date) return a.date < b.date ? 1 : -1
      return (b.createdAt || 0) - (a.createdAt || 0)
    })
  }

  /** 纯数据 → 视图模型：按月份分组，每月条目带短日期；每次返回全新对象 */
  function view () {
    const records = sorted()
    const byKey = {}
    const order = []
    records.forEach(function (r) {
      const key = format.groupKey(r.date)
      if (!byKey[key]) {
        byKey[key] = { key: key, label: format.groupLabel(r.date), items: [] }
        order.push(key)
      }
      byKey[key].items.push({
        id: r.id,
        title: r.title || "未命名",
        location: r.location || "",
        dateShort: format.ymdShort(r.date)
      })
    })
    return {
      title: "足迹",
      total: records.length,
      hint: "",
      groups: order.map(function (k) { return byKey[k] })
    }
  }

  /** 删除一条记录（真 store 会连带删照片），返回新视图 */
  function remove (id) {
    store.remove(id)
    return view()
  }

  return { view: view, remove: remove }
}

module.exports = { create: create }
