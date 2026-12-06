// A launcher's exit and shell/process probes cannot observe a dialog drawn by its application.
// Session-local, bounded hints guide the existing planner; this module never performs desktop input.
export const GUI_POLICY = 'GUI progress: after launching a desktop application or game, inspect its actual window before waiting for processes or logs. If one short check has no progress, change observation: discover desktop_windows, then desktop_observe(screenshot:true, marks:true). Read the image for launch options, modal dialogs and errors. Use a current semantic ref, or fresh image-bound coordinates with a postcondition; verify the returned image and application state. A launcher returning, absent logs, animation or a changed image alone does not prove successful launch. Keep foreground GUI checks within 15 seconds with an explicit timeout; longer monitoring belongs in background, and does not replace inspecting the window. Follow user takeover and uncertain-write guards. Never replay an uncertain action.';

const launch = command => /(?:^|[;&\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;]+\s+)*(?:\/[^\s;]+\/)?(?:gpu-mode\s+game\b|steam\s+(?:-applaunch\s+\d+|-silent\b|steam:\/\/rungameid\/\d+)|(?:xdg-open|gtk-launch)\s+[^\s;]+)/i.test(command);
const probe = command => /(?:\bsleep\s+\d|\b(?:ps|pgrep|pidof|stat|ls|tail)\b|\btest\s+-[ef]\s|\[\s+-[ef]\s)/.test(command);

export function createGuiRecovery() {
  const sessions = new Map();
  const seen = new WeakSet();
  const current = id => {
    const state = sessions.get(id);
    if (state && Date.now() - state.at < 15 * 60_000) return state;
    sessions.delete(id);
  };
  return {
    policy(event) {
      if (event.tools?.shell && Array.isArray(event.system)) event.system.push({ type: 'text', text: GUI_POLICY });
    },
    after(event) {
      if (seen.has(event)) return;
      seen.add(event);
      if (/desktop_observe$/.test(event.tool) && event.status === 'completed'
        && Array.isArray(event.result?.content) && event.result.content.some(part => part.type === 'image')) {
        sessions.delete(event.sessionID);
        return;
      }
      if (event.tool !== 'shell' || !event.sessionID || typeof event.input?.command !== 'string') return;
      const command = event.input.command;
      if (command.length > 16_384) return;
      const launched = launch(command);
      if (launched) {
        sessions.delete(event.sessionID);
        sessions.set(event.sessionID, { at: Date.now() });
        if (sessions.size > 64) sessions.delete(sessions.keys().next().value);
      }
      if (!launched && !(current(event.sessionID) && probe(command))) return;
      // Do not replace host/business feedback or reinterpret a launch failure as success.
      const feedback = {
        schema: 1, code: 'GUI_STATE_UNOBSERVED', task_success: 'NOT_PROVEN',
        reason: launched ? 'The launcher was called; its return does not show whether the app needs confirmation.'
          : 'This shell probe cannot establish whether the launched app is waiting on a dialog.',
        next_step: 'Use tool discovery for desktop_windows, select the intended live app (including separate dialogs), then desktop_observe with screenshot:true and marks:true. Read the actual image before another wait. Choose only an authorized visible action and verify its result.',
        automatic_execution: false, replay_allowed: false,
      };
      const owner = event.result ?? event.error;
      if (!owner || typeof owner !== 'object') return;
      owner.metadata = { ...owner.metadata, gui_recovery: feedback };
      if (event.result) {
        const part = { type: 'text', text: `GUI_STATE_UNOBSERVED: ${feedback.reason} ${feedback.next_step}` };
        event.result.content = typeof event.result.content === 'string'
          ? `${event.result.content}\n${part.text}` : [...(event.result.content ?? []), part];
      }
    },
    close() { sessions.clear(); },
  };
}
