"use strict"
/**
 * feature-harness.js —— 功能类测试脚手架
 *
 * 两个职责：
 *   1. 按相对路径加载 core.js / browser.js（每次清 require 缓存，避免用例互串）
 *   2. 枚举 shared/features 下所有功能目录，供架构护栏扫描
 */

const fs = require("node:fs")
const path = require("node:path")

const FEATURES_ROOT = path.resolve(__dirname, "..", "..", "..", "shared", "features")

/**
 * 清缓存后加载一个模块。
 * @param {string} relPath 相对 apps/upup 的路径，如 "shared/features/todo/core.js"
 * @returns {object} 模块 exports
 */
function loadModule (relPath) {
  const abs = path.resolve(__dirname, "..", "..", "..", relPath)
  delete require.cache[require.resolve(abs)]
  return require(abs)
}

/** 加载 core.js */
function loadCore (featureRelPath) { return loadModule(featureRelPath + "/core.js") }

/** 加载 browser.js（调用前须已 install DOM 桩） */
function loadBrowser (featureRelPath) { return loadModule(featureRelPath + "/browser.js") }

/**
 * 深度遍历 shared/features，返回所有功能目录的相对路径（相对 shared/features）。
 * @returns {string[]} 如 ["todo", "knowledge/quiz", "tools/json-format"]
 */
function listFeatures () {
  const out = []
  function walk (dir, prefix) {
    const entries = fs.readdirSync(dir, { withFileTypes: true })
    const hasCore = entries.some(function (e) { return e.isFile() && e.name === "core.js" })
    if (hasCore) out.push(prefix)
    entries.forEach(function (e) {
      if (e.isDirectory()) walk(path.join(dir, e.name), prefix ? prefix + "/" + e.name : e.name)
    })
  }
  walk(FEATURES_ROOT, "")
  return out.sort()
}

module.exports = {
  FEATURES_ROOT: FEATURES_ROOT,
  loadCore: loadCore,
  loadBrowser: loadBrowser,
  listFeatures: listFeatures
}
