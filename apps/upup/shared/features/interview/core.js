"use strict"
/**
 * interview/core.js —— 面试题库逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 interview 域，可注入测试替身。
 * toggle 是收藏开关；toggleReview 对应详情页「标记已复习」。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const md = require("../../core/md.js")

function toItem (q) {
  const cat = constants.techCategory(q.category)
  const diff = constants.difficulty(q.difficulty)
  return {
    id: q.id,
    question: q.question,
    title: q.question,
    excerpt: md.preview(q.answer || "", 60),
    color: cat.color,
    categoryLabel: cat.label,
    difficultyLabel: diff.label,
    difficultyColor: diff.color,
    reviewCount: q.reviewCount || 0,
    starred: !!q.starred
  }
}

/** 收藏优先，其次按创建时间倒序（同 interview/index.js:53-56） */
function sortQuestions (list) {
  return list.slice().sort(function (a, b) {
    if (!!a.starred !== !!b.starred) return a.starred ? -1 : 1
    return new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime()
  })
}

/**
 * 创建面试题库逻辑核。
 * @param {{store?: object}} [opts]
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.interview

  function view () {
    const items = sortQuestions(store.getAll()).map(toItem)
    return {
      title: "面试题库",
      items: items,
      count: items.length,
      starredCount: items.filter(function (i) { return i.starred }).length
    }
  }

  function find (id) {
    const item = store.find(id)
    return item ? Object.assign({}, item) : null
  }

  function add (payload) {
    const input = payload || {}
    const question = String(input.question || "").trim()
    const answer = String(input.answer || "").trim()
    if (!question || !answer) return view()
    store.add({
      question: question,
      answer: answer,
      category: input.category || "frontend",
      difficulty: input.difficulty || "med",
      starred: !!input.starred,
      reviewCount: 0
    })
    return view()
  }

  function update (id, patch) { store.update(id, patch || {}); return view() }
  function remove (id) { store.remove(id); return view() }

  function toggle (id) {
    const item = store.find(id)
    if (item) store.update(id, { starred: !item.starred })
    return view()
  }

  function toggleReview (id) {
    const item = store.find(id)
    if (item) {
      store.update(id, {
        reviewCount: (item.reviewCount || 0) + 1,
        lastReviewed: new Date().toISOString()
      })
    }
    return view()
  }

  return {
    view: view, find: find, add: add, update: update,
    remove: remove, toggle: toggle, toggleReview: toggleReview
  }
}

module.exports = { create: create }
