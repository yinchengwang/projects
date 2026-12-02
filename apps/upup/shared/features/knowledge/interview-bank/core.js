"use strict"
/**
 * knowledge/interview-bank/core.js —— 面试题库逻辑核（零 DOM）
 *
 * 题目来自 seed-data.INTERVIEW_BANK（algorithm/interview 两类静态题），
 * 浏览/收藏状态来自 stores.interviewBank 对象域（viewed/bookmarks）。
 */

const khStores = require("../../../knowledge/stores.js")
const seedData = require("../../../knowledge/seed-data.js")

/**
 * @param {{store?: object, seedData?: object, bank?: string}} [opts]
 * @returns {{view: Function, switchBank: Function, filterCategory: Function, pickCategory: Function,
 *            search: Function, showBookmarks: Function, open: Function, toggleBookmark: Function,
 *            close: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.interviewBank
  const seed = options.seedData || seedData
  const state = {
    bank: options.bank || "algorithm",
    category: "",
    query: "",
    showBookmarks: false,
    currentId: ""
  }

  function source () {
    const banks = seed.INTERVIEW_BANK || {}
    return banks[state.bank] || []
  }

  function allQuestions () {
    const banks = seed.INTERVIEW_BANK || {}
    return (banks.algorithm || []).concat(banks.interview || [])
  }

  function view () {
    const st = store.get()
    const viewed = st.viewed || []
    const bookmarks = st.bookmarks || []
    const src = source()
    const categories = []
    src.forEach(function (q) { if (categories.indexOf(q.category) < 0) categories.push(q.category) })
    const q = String(state.query || "").trim().toLowerCase()
    let list = src
    if (state.showBookmarks) list = list.filter(function (item) { return bookmarks.indexOf(item.id) >= 0 })
    if (state.category) list = list.filter(function (item) { return item.category === state.category })
    if (q) list = list.filter(function (item) { return String(item.question).toLowerCase().indexOf(q) >= 0 })

    let current = null
    if (state.currentId) {
      const found = allQuestions().filter(function (item) { return item.id === state.currentId })[0]
      if (found) {
        current = {
          id: found.id, question: found.question, category: found.category, difficulty: found.difficulty,
          bookmarked: bookmarks.indexOf(found.id) >= 0, answer: found.answer || ""
        }
      }
    }

    return {
      banks: [
        { key: "algorithm", label: "算法" },
        { key: "interview", label: "后端" }
      ],
      bank: state.bank,
      categories: categories,
      category: state.category,
      query: state.query,
      showBookmarks: state.showBookmarks,
      viewedCount: viewed.length,
      bookmarkCount: bookmarks.length,
      list: list.map(function (item) {
        return {
          id: item.id, question: item.question, category: item.category, difficulty: item.difficulty,
          viewed: viewed.indexOf(item.id) >= 0, bookmarked: bookmarks.indexOf(item.id) >= 0
        }
      }),
      current: current
    }
  }

  function switchBank (key) { state.bank = String(key || "algorithm"); state.category = ""; state.currentId = ""; return view() }
  function filterCategory (cat) { state.category = String(cat || ""); return view() }
  function pickCategory (cat) { return filterCategory(state.category === cat ? "" : cat) }
  function search (text) { state.query = String(text || ""); return view() }
  function showBookmarks (on) { state.showBookmarks = !!on; return view() }

  function open (id) {
    const found = allQuestions().filter(function (item) { return item.id === id })[0]
    if (!found) return view()
    if (store.markViewed) store.markViewed(id)
    else {
      const st = store.get()
      if ((st.viewed || []).indexOf(id) < 0) store.update({ viewed: (st.viewed || []).concat([id]) })
    }
    state.currentId = id
    return view()
  }

  function toggleBookmark (id) {
    if (!id) id = state.currentId
    if (!id) return view()
    if (store.toggleBookmark) store.toggleBookmark(id)
    else {
      const st = store.get()
      const list = (st.bookmarks || []).slice()
      const i = list.indexOf(id)
      if (i >= 0) list.splice(i, 1)
      else list.push(id)
      store.update({ bookmarks: list })
    }
    return view()
  }

  function close () { state.currentId = ""; return view() }

  return {
    view: view, switchBank: switchBank, filterCategory: filterCategory, pickCategory: pickCategory,
    search: search, showBookmarks: showBookmarks, open: open, toggleBookmark: toggleBookmark,
    close: close, state: state
  }
}

module.exports = { create: create }
