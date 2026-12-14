"""Smoke tests for Redline. Standard library only.

Run from the repository root:  python3 -m unittest discover -s tests -v

They start the real server on a free port with an empty temporary config
folder and a temporary media folder, so nothing on your machine is touched.
"""
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Receiver:
    """A tiny local web server that records the JSON it is sent."""

    def __init__(self):
        self.got = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get('Content-Length') or 0)
                outer.got.append(json.loads(self.rfile.read(n)))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        self.url = 'http://127.0.0.1:%d/hook' % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()


class Compiles(unittest.TestCase):
    def test_python_files_compile(self):
        for name in ('server.py', 'runner.py', 'common.py'):
            with open(os.path.join(ROOT, name), encoding='utf-8') as f:
                compile(f.read(), name, 'exec')


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = os.path.join(cls.tmp.name, 'config')
        cls.media = os.path.join(cls.tmp.name, 'media')
        os.makedirs(cls.home)
        shutil.copy(os.path.join(ROOT, 'index.html'), os.path.join(cls.home, 'index.html'))  # the Docker entrypoint does this too
        os.makedirs(cls.media)
        cls.port = free_port()
        env = dict(os.environ, REDLINE_HOME=cls.home, REDLINE_PORT=str(cls.port),
                   REDLINE_LISTEN='127.0.0.1', REDLINE_MEDIA_ROOT=cls.media)
        cls.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'server.py')], cwd=ROOT, env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.base = 'http://127.0.0.1:%d/' % cls.port
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + 'rest', timeout=1).read()
                return
            except Exception:
                time.sleep(0.2)
        cls.proc.kill()
        raise RuntimeError('the server did not start')

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        cls.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.status, r.read()

    def post(self, path, body=None):
        req = urllib.request.Request(self.base + path, data=json.dumps(body or {}).encode(), method='POST',
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')


class Page(ServerCase):
    def test_page_loads(self):
        status, body = self.get('')
        self.assertEqual(status, 200)
        self.assertIn(b'Redline', body)

    def test_status_has_expected_parts(self):
        _, body = self.get('status')
        st = json.loads(body)
        for key in ('current', 'queue', 'history', 'totals', 'run'):
            self.assertIn(key, st)


class RestEndpoint(ServerCase):
    FIELDS = ('state', 'working', 'queue_started', 'stop_reason', 'job', 'percent', 'eta_seconds', 'fps', 'speed',
              'queue_length', 'free_gb', 'films_done', 'host', 'warning', 'warning_text', 'eta_at',
              'queue_eta_seconds', 'queue_eta_at', 'queue_size_gb', 'queue_frees_gb', 'films_failed',
              'last_error', 'input_gb', 'output_gb', 'projected_gb', 'size_ratio')

    def test_fields_present_when_idle(self):
        _, body = self.get('rest')
        data = json.loads(body)
        for key in self.FIELDS:
            self.assertIn(key, data, key)
        self.assertFalse(data['working'])
        self.assertFalse(data['warning'])
        self.assertIsNone(data['eta_at'])

    def test_ha_alias_matches(self):
        self.assertEqual(set(json.loads(self.get('ha')[1])), set(json.loads(self.get('rest')[1])))


class Settings(ServerCase):
    def test_bad_webhook_is_refused(self):
        for bad in ('ftp://example.com/x', 'not a url', 'http://a b/c'):
            status, _ = self.post('settings', {'webhook_url': bad})
            self.assertEqual(status, 400, bad)

    def test_good_webhook_is_saved_and_cleared(self):
        status, _ = self.post('settings', {'webhook_url': 'http://127.0.0.1:9/hook'})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(self.get('settings')[1])['settings']['webhook_url'], 'http://127.0.0.1:9/hook')
        self.post('settings', {'webhook_url': ''})
        self.assertEqual(json.loads(self.get('settings')[1])['settings']['webhook_url'], '')

    def test_library_folder_must_be_inside_media_root(self):
        status, _ = self.post('settings', {'library_dir': '/etc'})
        self.assertEqual(status, 400)


class Webhook(ServerCase):
    def test_test_button_posts_a_test_event(self):
        rx = Receiver()
        try:
            status, _ = self.post('notify_test', {'urls': '', 'webhook': rx.url})
            self.assertEqual(status, 200)
            self.assertEqual(rx.got[-1]['event'], 'test')
        finally:
            rx.stop()

    def test_nothing_to_test_is_an_error(self):
        status, _ = self.post('notify_test', {'urls': '', 'webhook': ''})
        self.assertEqual(status, 400)


class Guards(ServerCase):
    def test_delete_outside_media_is_refused(self):
        status, _ = self.post('lib_delete', {'path': '/etc/passwd', 'keep': '/etc/hosts'})
        self.assertGreaterEqual(status, 400)


class RunnerEvents(unittest.TestCase):
    """The runner posts each event to the webhook when one is set."""

    def test_events_reach_the_webhook(self):
        tmp = tempfile.TemporaryDirectory()
        os.environ['REDLINE_HOME'] = tmp.name
        import common
        import runner
        rx = Receiver()
        cfg = dict(common.load_settings(), webhook_url=rx.url, notify_urls='', notify_started=True,
                   notify_done=True, notify_failed=True, notify_queue=True)
        runner.load_settings = lambda: cfg
        threading.Thread(target=runner.outbox_worker, daemon=True).start()
        try:
            runner.notify_job({'result': 'ok', 'out': '/m/Film.mkv', 'insize': 20e9, 'outsize': 8e9,
                               'elapsed': 7200, 'verified': True, 'verify_notes': []})
            runner.notify_job({'result': 'failed', 'out': '/m/Bad.mkv', 'error': 'boom', 'rc': 1})
            runner.send('started', 'Encode started: Film.mkv', 'Source 20 GB.', job='Film.mkv')
            runner.send('failed', 'Encode queue stopped', 'Problem.', event='queue_stopped', extra={'reason': 'Problem'})
            runner.send('queue', 'Encode queue finished', '1 done.', extra={'done': 1})
            for _ in range(50):
                if len(rx.got) >= 5:
                    break
                time.sleep(0.1)
            events = sorted(g['event'] for g in rx.got)
            self.assertEqual(events, ['done', 'failed', 'queue_finished', 'queue_stopped', 'started'])
            done = [g for g in rx.got if g['event'] == 'done'][0]
            self.assertEqual(done['job'], 'Film.mkv')
            self.assertEqual(done['saved_gb'], 12.0)
            self.assertTrue(done['verified'])
            cfg['webhook_url'] = ''
            count = len(rx.got)
            runner.send('done', 'x', 'y')
            time.sleep(0.5)
            self.assertEqual(len(rx.got), count)
        finally:
            rx.stop()
            tmp.cleanup()


if __name__ == '__main__':
    unittest.main()
