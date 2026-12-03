"use strict"
/**
 * trip/new-trip/core.js —— 新建足迹逻辑核（零 DOM）
 *
 * 表单收集与照片选择由 browser 层负责；core 只做字段校验、标签切分与
 * 调用真实 store.add(payload)（store 来自 shared/trip/store.js，由外部注入）。
 * 照片以 {photoId, blob} 数组从 browser 透传，core 不读字节、不碰 IndexedDB。
 */

/**
 * @param {{store: object}} opts
 * @returns {{add: Function}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store
  if (!store || typeof store.add !== "function") throw new Error("new-trip 核心需要注入 store")

  /** 把逗号/顿号分隔的标签文本切成数组（同源页面 new-trip.js:203-206） */
  function parseTags (text) {
    return String(text || "")
      .split(/[,，]/)
      .map(function (s) { return s.trim() })
      .filter(function (s) { return !!s })
  }

  /**
   * 校验并新增一条记录。
   * @param {object} input 表单字段（title/date/location/weather/companions/tagsText/notes/photos）
   * @returns {Promise<object|null>} 新记录；无效输入返回 null
   */
  function add (input) {
    const form = input || {}
    const title = String(form.title || "").trim()
    const date = String(form.date || "").trim()
    if (!title || !date) return Promise.resolve(null)
    return store.add({
      title: title,
      date: date,
      weather: String(form.weather || "").trim(),
      location: String(form.location || "").trim(),
      companions: String(form.companions || "").trim(),
      tags: parseTags(form.tagsText),
      notes: String(form.notes || "").trim(),
      photos: Array.isArray(form.photos) ? form.photos.slice() : []
    })
  }

  return { add: add }
}

module.exports = { create: create }
