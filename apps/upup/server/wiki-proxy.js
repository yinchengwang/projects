"use strict"
const http = require("node:http")

/**
 * 把 /wiki/** 剥前缀后反代到本机 Python 服务。
 * @param {() => {port: number, ready: boolean, error: string|null}} getState
 */
function createWikiProxy(getState) {
  return function (req, innerPath, res) {
    const state = getState()
    if (!state.ready) {
      const msg = state.error || "Wiki 服务正在启动，请稍候"
      res.writeHead(503, { "Content-Type": "text/html; charset=utf-8" })
      res.end("<!doctype html><title>upup · Wiki</title><p>" + msg + "</p>")
      return
    }
    const proxyReq = http.request({
      host: "127.0.0.1", port: state.port, path: innerPath, method: req.method,
      headers: { "content-type": req.headers["content-type"] || "application/json" }
    }, function (proxyRes) {
      res.writeHead(proxyRes.statusCode, proxyRes.headers)
      proxyRes.pipe(res)
    })
    proxyReq.on("error", function (err) {
      res.writeHead(502, { "Content-Type": "text/plain; charset=utf-8" })
      res.end("Wiki 服务连接失败：" + (err && err.code || "未知错误"))
    })
    if (req.method === "POST" || req.method === "PUT" || req.method === "PATCH") req.pipe(proxyReq)
    else proxyReq.end()
  }
}

module.exports = { createWikiProxy }
