// Same look, same picture: say so on the second time, not the fourth. 2026-10-17 audit (R4): the model alternated two
// identical zooms six times each (re-verifying text it had already read); the core repeat guard refuses only from the
// fifth identical result. Per session and request; the note never changes the image, only adds a line.
import {createHash} from 'node:crypto';

export function createSeen(limit = 512) {
  const seen = new Map();
  let calls = 0;
  return {
    note(sessionID, request, image) {
      calls++;
      const key = `${sessionID}\0${JSON.stringify(request)}`;
      const digest = createHash('sha256').update(image).digest('hex');
      const before = seen.get(key);
      seen.delete(key);
      seen.set(key, {digest, call: calls, times: before?.digest === digest ? before.times + 1 : 1});
      if (seen.size > limit) seen.delete(seen.keys().next().value);
      if (before?.digest !== digest) return '';
      const times = before.times + 1;
      return `This picture is identical to the one the same request returned ${calls - before.call} call${calls - before.call === 1 ? '' : 's'} ago (${times} identical times): nothing changed there. Use what you already saw, look somewhere else, or act.`;
    },
  };
}
