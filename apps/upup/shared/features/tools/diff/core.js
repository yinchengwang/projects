"use strict"
/**
 * tools/diff/core.js —— 文本 Diff 工具逻辑核（零 DOM）
 *
 * 真实签名与简报不同：codetools.diffText(a, b) 返回逐字符操作数组
 *   [{type:'eq'|'add'|'del', text:string}, ...]
 * 这里转成带 + / - / 空格前缀的文本输出。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} a 原文
   * @param {string} b 新文
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (a, b) {
    const left = String(a === undefined || a === null ? "" : a)
    const right = String(b === undefined || b === null ? "" : b)
    try {
      const ops = codetools.diffText(left, right)
      const output = ops.map(function (op) {
        const sign = op.type === "add" ? "+ " : op.type === "del" ? "- " : "  "
        return sign + op.text
      }).join("")
      return { ok: true, output: output, error: "" }
    } catch (e) {
      return { ok: false, output: "", error: "文本对比失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
