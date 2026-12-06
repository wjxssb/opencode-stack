// How the model calls a native browser tool in this host. OpenCode advertises an MCP tool either at top level
// (options.codemode === false) or only inside CodeMode `execute` as tools["<server>"].<name>(...). 2026-10-17 audit
// (R4, R5): the look/zoom text said "browser_click target e12"; the model called a top-level browser_click that
// does not exist here ("No tool named browser_click"), then clicked through page JavaScript instead.
export async function callForm(native, server, name) {
  let tool;
  try { tool = await native(`${server}_${name}`); } catch { return {direct: false, path: `tools[${JSON.stringify(server)}].${name}`}; }
  return tool?.options?.codemode === false ? {direct: true, name: tool.id ?? `${server}_${name}`} : {direct: false, path: `tools[${JSON.stringify(server)}].${name}`};
}

export const callText = (form, args) => form.direct ? `${form.name} ${args}` : `execute → await ${form.path}(${args})`;
