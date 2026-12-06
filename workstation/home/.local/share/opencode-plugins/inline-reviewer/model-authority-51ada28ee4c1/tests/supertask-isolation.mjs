import fs from "node:fs";
import os from "node:os";
import path from "node:path";

// No production state, identity markers, or controls may be used by these tests.
const root = fs.mkdtempSync(path.join(os.tmpdir(), "review-supertask-state-"));
process.env.XDG_DATA_HOME = path.join(root, "data");
process.env.XDG_CONFIG_HOME = path.join(root, "config");
process.env.XDG_STATE_HOME = path.join(root, "state");
process.on("exit", () => fs.rmSync(root, { recursive: true, force: true }));
