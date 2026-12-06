// The part of a shell's output the waiting model has not seen yet. Claude Code's BashOutput and
// Codex's unified exec both return the output produced since the caller last looked;
// supervisor_wait does the same, so a wait that ends says what the command (local, or remote over
// SSH) has been printing, not only that it is alive. It reads the host's capture file directly,
// like outputProgress's stat: one synchronous, size-bounded local read, so it never extends a
// wait past its deadline and never touches the process.
import { closeSync, fstatSync, openSync, readSync } from "node:fs"

// The host truncates every tool result to its tool_output limit (ToolOutput.MAX_BYTES, 50 KiB by
// default) and saves the rest to a file, so a wait never reads more than that.
export const HOST_TOOL_OUTPUT_MAX_BYTES = 50 * 1024
// Cursors kept per (session, shell). Shells are few; the bound only stops unbounded growth.
const MAX_CURSORS = 512

// A carriage return redraws the current line on a terminal (progress bars, download meters).
// Show what the terminal would show: the text after the last \r of each line.
export function asTerminalShows(text) {
  return text.split("\n").map((line) => {
    const body = line.endsWith("\r") ? line.slice(0, -1) : line
    const at = body.lastIndexOf("\r")
    return at < 0 ? body : body.slice(at + 1)
  }).join("\n")
}

// Bytes of `buffer` that end on a UTF-8 character boundary; a character still being written stays
// unseen and is shown whole on the next look.
function completeUtf8(buffer) {
  for (let back = 1; back <= Math.min(3, buffer.length); back++) {
    const byte = buffer[buffer.length - back]
    if ((byte & 0xc0) === 0x80) continue // continuation byte: keep looking for the lead byte
    const need = byte >= 0xf0 ? 4 : byte >= 0xe0 ? 3 : byte >= 0xc0 ? 2 : 1
    return need > back ? buffer.length - back : buffer.length
  }
  return buffer.length
}

export function readFilePage(file, { cursor, limit }) {
  const fd = openSync(file, "r")
  try {
    const size = fstatSync(fd).size
    const start = Math.min(cursor, size)
    const buffer = Buffer.alloc(Math.min(limit, size - start))
    const read = buffer.length ? readSync(fd, buffer, 0, buffer.length, start) : 0
    const used = completeUtf8(buffer.subarray(0, read))
    return { bytes: buffer.subarray(0, used), cursor: start + used, size }
  } finally { closeSync(fd) }
}

export function createOutputView({ readPage = readFilePage, maxBytes = HOST_TOOL_OUTPUT_MAX_BYTES } = {}) {
  const cursors = new Map()
  const remember = (key, cursor) => {
    cursors.delete(key)
    cursors.set(key, cursor)
    if (cursors.size > MAX_CURSORS) cursors.delete(cursors.keys().next().value)
  }
  return {
    /** Output after this session's last look at this shell; the newest part when it exceeds `limit`. */
    unseen({ sessionID, shellID, file, limit = maxBytes }) {
      const bound = Math.min(maxBytes, Number.isSafeInteger(limit) && limit >= 0 ? limit : maxBytes)
      const key = `${sessionID}\0${shellID}`
      const from = cursors.get(key) ?? 0
      if (bound === 0) return { omitted: true }
      let page = readPage(file, { cursor: from, limit: bound })
      let start = from
      if (page.size - from > bound) {
        start = page.size - bound
        page = readPage(file, { cursor: start, limit: bound })
      }
      let bytes = page.bytes
      let skipped = start - from
      // Started inside a line: drop its partial head instead of showing a fragment.
      if (skipped > 0) {
        const newline = bytes.indexOf(0x0a)
        if (newline >= 0 && newline < bytes.length - 1) {
          skipped += newline + 1
          bytes = bytes.subarray(newline + 1)
        }
      }
      remember(key, page.cursor)
      return { text: asTerminalShows(bytes.toString("utf8")), from, cursor: page.cursor, size: page.size, skipped }
    },
  }
}

/** The model-facing section for a view result, or a read failure (which never changes the wait's facts). */
export function describeUnseen(view, { file = null } = {}) {
  if (view?.error === "ENOENT") return "The host no longer retains this shell's output file."
  if (view?.error) return `Output since your last look could not be read (${view.error}); the facts above still hold.`
  if (!view || view.omitted) return ""
  const where = file ? `; full output: ${file}` : ""
  if (view.cursor === view.from)
    return `No new output since your last look (${view.size} bytes captured in total${where}).`
  const skipped = view.skipped > 0 ? ` ${view.skipped} earlier unseen bytes are not shown${where}.` : ""
  const body = view.text.endsWith("\n") ? view.text : `${view.text}\n`
  return `New output since your last look (bytes ${view.from + view.skipped}-${view.cursor} of ${view.size}).${skipped}\n----- output -----\n${body}----- end of output -----`
}
