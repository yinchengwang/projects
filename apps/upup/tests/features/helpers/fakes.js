"use strict"
/**
 * fakes.js —— 功能类测试用的存储替身
 *
 * 与 shared/core/store.js 的 createListStore / createObjectStore 保持同名方法，
 * 但数据放内存数组，不碰 localStorage —— 这样 core 测试可以在无 DOM 环境跑。
 */

/**
 * 造一个列表存储替身。
 * @param {Array<object>} initial 初始记录
 * @returns {object} 具备 getAll/getOpen/add/update/remove/find/toggle/count/setAll 的假存储
 */
function createFakeListStore (initial) {
  const items = (initial || []).map(function (item, index) {
    return Object.assign({ id: "f" + index }, item)
  })

  function find (id) {
    return items.find(function (item) { return item.id === id }) || null
  }

  return {
    items: items,
    getAll: function () { return items.slice() },
    setAll: function (next) { items.length = 0; (next || []).forEach(function (i) { items.push(i) }) },
    getOpen: function () { return items.filter(function (i) { return !i.done }) },
    add: function (payload) {
      const item = Object.assign({ id: "new" + items.length }, payload)
      items.push(item)
      return item
    },
    update: function (id, patch) {
      const item = find(id)
      if (!item) return null
      Object.assign(item, patch)
      return item
    },
    remove: function (id) {
      const i = items.findIndex(function (item) { return item.id === id })
      if (i < 0) return false
      items.splice(i, 1)
      return true
    },
    find: find,
    toggle: function (id) {
      const item = find(id)
      if (!item) return null
      item.done = !item.done
      return item
    },
    count: function () { return items.length }
  }
}

/**
 * 造一个对象存储替身。
 * @param {object} initial 初始值
 * @returns {object} 具备 get/update/replace 的假存储
 */
function createFakeObjectStore (initial) {
  let value = Object.assign({}, initial || {})
  return {
    get: function () { return Object.assign({}, value) },
    update: function (patch) {
      value = Object.assign({}, value, patch)
      return Object.assign({}, value)
    },
    replace: function (next) { value = Object.assign({}, next || {}); return Object.assign({}, value) }
  }
}

module.exports = { createFakeListStore: createFakeListStore, createFakeObjectStore: createFakeObjectStore }
