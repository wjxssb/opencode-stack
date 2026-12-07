// Runtime state is independent of the release directory and current workspace.
import os from "node:os";
import path from "node:path";
export function dataRoot() { return process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share"); }
export function reviewerPath(...parts) { return path.join(dataRoot(), "opencode", "inline-reviewer", ...parts); }
export function traceRoot() { return path.join(dataRoot(), "opencode-trace"); }
