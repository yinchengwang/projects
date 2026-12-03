"use strict"
/**
 * trip/trip-detail/core.js —— 足迹详情逻辑核（零 DOM）
 *
 * 按真实 store（shared/trip/store.js）方法工作：get(id) / update(id,patch) /
 * getPhotoUrls(id)。取照片 URL 由 store 内部走 shared/photos.js，core 不碰照片字节。
 * 日期与标签格式化复用 shared/trip/format.js（纯字符串，无 DOM）。
 */

const format = require("../../../trip/format.js")

function toDetail (t) {
  if (!t) return null
  return {
    id: t.id,
    title: t.title || "未命名",
    dateText: format.ymdPretty(t.date),
    location: t.location || "",
    weather: t.weather || "",
    companions: t.companions || "",
    notes: t.notes || "",
    tagsText: (t.tags || []).join(" ")
  }
}

/**
 * @param {{store: object}} opts
 * @returns {{load: Function, update: Function, view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store
  if (!store || !store.get || !store.getPhotoUrls) throw new Error("trip-detail 核心需要注入 store")
  const state = { trip: null, photos: [], error: "" }

  /** 读记录 + 照片 URL，组装视图；每次返回全新对象 */
  function view () {
    return {
      trip: state.trip ? Object.assign({}, state.trip) : null,
      photos: state.photos.map(function (p) { return Object.assign({}, p) }),
      error: state.error
    }
  }

  /** 拉取失败写进 state.error 并返回可用 vm —— 不抛、也不留空态 */
  function fail (err) {
    state.error = String((err && err.message) || err)
    return view()
  }

  function load (id) {
    state.photos = []
    state.error = ""
    return Promise.resolve(store.get(id)).then(function (t) {
      state.trip = toDetail(t)
      if (!t) return view()
      return Promise.resolve(store.getPhotoUrls(id)).then(function (urls) {
        state.photos = Array.isArray(urls) ? urls.slice() : []
        return view()
      })
    }).catch(fail)
  }

  function update (id, patch) {
    state.error = ""
    return Promise.resolve(store.update(id, patch)).then(function (t) {
      state.trip = toDetail(t)
      return view()
    }).catch(fail)
  }

  return { load: load, update: update, view: view, state: state }
}

module.exports = { create: create }
