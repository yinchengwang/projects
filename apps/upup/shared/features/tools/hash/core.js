"use strict"
/**
 * tools/hash/core.js —— 哈希工具逻辑核（零 DOM）
 * 复用 codetools.js 的 djb2 / crc32（各返回 8 位十六进制字符串）。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} input 原始文本
   * @param {string} algo "djb2" | "crc32"
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (input, algo) {
    const text = String(input === undefined || input === null ? "" : input)
    try {
      if (algo === "djb2") return { ok: true, output: codetools.djb2(text), error: "" }
      if (algo === "crc32") return { ok: true, output: codetools.crc32(text), error: "" }
      return { ok: false, output: "", error: "未知算法：" + algo }
    } catch (e) {
      return { ok: false, output: "", error: "哈希计算失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
