"""busy() against a fake OpenCode API with a local and a remote (SSH) workspace location."""
import http.server, importlib.util, json, tempfile, threading, unittest
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

spec = importlib.util.spec_from_file_location('update', Path(__file__).with_name('update.py'))
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)

REMOTE = {'directory': '/home/debian', 'workspaceID': 'wrk_ssh_test'}
STATE = {'forms': {}, 'permissions': {}}


class Api(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('content-type', 'application/json')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/api/session/active':
            return self.reply(200, {'data': []})
        if url.path == '/api/experimental/runtime/catalog':
            return self.reply(200, {'data': {'locations': [{'directory': '/home/frank'}, REMOTE]}})
        directory = parse_qs(url.query).get('location[directory]', [''])[0]
        # The real server: a remote directory without its workspace header is looked up locally → 500.
        if directory == REMOTE['directory'] and self.headers.get('x-opencode-workspace') != REMOTE['workspaceID']:
            return self.reply(500, {'error': 'Directory not found: /home/debian'})
        table = STATE['forms'] if url.path == '/api/form' else STATE['permissions']
        return self.reply(200, {'data': table.get(directory, [])})


class Busy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Api)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        service = Path(tempfile.mkdtemp()) / 'service.json'
        service.write_text(json.dumps({'hostname': '127.0.0.1', 'port': cls.server.server_address[1], 'password': 'x'}))
        update.SERVICE = service
        update.UTP_LEDGER = update.ENGMEM_JOBS = Path('/nonexistent')

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        STATE['forms'].clear(); STATE['permissions'].clear()

    def test_idle_with_a_remote_workspace_location(self):
        self.assertIsNone(update.busy())

    def test_pending_form_in_the_remote_workspace_is_seen(self):
        STATE['forms']['/home/debian'] = [{'id': 'f1'}]
        self.assertEqual(update.busy(), 'PENDING_FORM:/home/debian')

    def test_pending_permission_locally_is_seen(self):
        STATE['permissions']['/home/frank'] = [{'id': 'p1'}]
        self.assertEqual(update.busy(), 'PENDING_PERMISSION:/home/frank')

    def test_a_failing_request_still_fails_closed_and_names_it(self):
        old = REMOTE['workspaceID']
        REMOTE['workspaceID'] = 'wrk_other'          # catalog and server disagree: the server answers 500
        try:
            original = Api.do_GET
            def strict(handler):
                if 'location' in handler.path and 'debian' in handler.path:
                    return handler.reply(500, {})
                return original(handler)
            Api.do_GET = strict
            self.assertEqual(update.busy(), 'BUSY_CHECK_UNAVAILABLE:HTTP 500 /api/form')
        finally:
            Api.do_GET = original
            REMOTE['workspaceID'] = old


if __name__ == '__main__':
    unittest.main()
