// Loaded with `node --import` before the Excalidraw canvas server (mcp-excalidraw-server 2.2.0, which allows every
// origin with cors() and checks no Host): its HTTP server answers only requests addressed to its own loopback address
// and port, and no browser page of another origin. A page in any browser could otherwise read, change or delete the
// canvas the agent reads back (2026-12-05 review), and a DNS-rebinding name could reach it by Host.
import http from "node:http"
import { syncBuiltinESMExports } from "node:module"

const port = String(process.env.PORT || "3000")
const hosts = new Set([`127.0.0.1:${port}`, `localhost:${port}`, `[::1]:${port}`])
const origins = new Set([`http://127.0.0.1:${port}`, `http://localhost:${port}`, `http://[::1]:${port}`])
const allowed = (req) => hosts.has(String(req.headers.host || "").toLowerCase()) && (!req.headers.origin || origins.has(String(req.headers.origin).toLowerCase()))

const createServer = http.createServer
http.createServer = function (...args) {
  const server = createServer.apply(this, args)
  const emit = server.emit
  server.emit = function (event, req, out, ...rest) {
    if ((event === "request" || event === "upgrade") && req && !allowed(req)) {
      if (event === "request") {
        out.writeHead(403, { "content-type": "text/plain" })
        out.end("forbidden: this canvas answers only its own loopback address and page\n")
      } else out.destroy()
      return true
    }
    return emit.call(this, event, req, out, ...rest)
  }
  return server
}
// The server imports { createServer } from "http": named imports of a builtin see the patch only once synced.
syncBuiltinESMExports()
