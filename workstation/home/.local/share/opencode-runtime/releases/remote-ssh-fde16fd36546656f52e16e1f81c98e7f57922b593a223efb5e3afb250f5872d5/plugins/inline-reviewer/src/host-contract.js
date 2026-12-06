// Fixed OpenCode 2.0.7 CLI adapter. Business/session ownership stays in the host.
// The beta-prefixed call vocabulary is private to the existing reviewer backend.
// Public 2.0.7 operation IDs were checked against the actual server OpenAPI.
const operations = new Map([
  ...['create', 'get', 'compact', 'remove', 'list', 'context', 'interrupt'].map(
    name => [`v2.session.${name}`, `session.${name}`],
  ),
  ['v2.session.wait', 'experimental.session.wait'],
  ['v2.message.list', 'session.message.list'],
]);

export function hostArguments(args) {
  if (args[0] !== 'api' || !args[1]?.startsWith('v2.')) return args;
  const operation = operations.get(args[1]);
  if (!operation) throw new Error(`Unsupported OpenCode 2.0.7 operation mapping: ${args[1]}`);
  return [args[0], operation, ...args.slice(2)];
}
