"""Money 看板的 NAS 服务：同步持仓 + 转发网页。

- GET  /api/state  读出 NAS 上保存的持仓（没有时 data 为 null）。
- PUT  /api/state  保存持仓，以最后一次保存为准；旧版本留在 data/history/ 里（最多 100 份）。
- 其他 GET 请求转发到 GitHub Pages 上的网站，所以在 NAS 地址打开的网页始终是最新版，
  并且和 /api/state 同源。GitHub 连不上时用上一次取到的内容。

只用 Python 标准库。持仓只存在 DATA_DIR 里，不发到别处。
"""
import json
import os
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITE = os.environ.get('SITE', 'https://hailloe.github.io/Money').rstrip('/')
DATA_DIR = os.environ.get('DATA_DIR', '/data')
PORT = int(os.environ.get('PORT', '8090'))
STATE = os.path.join(DATA_DIR, 'state.json')
HISTORY = os.path.join(DATA_DIR, 'history')
KEEP = 100
MAX_BODY = 5 * 1024 * 1024
CACHE_SECONDS = 60
CORS_ORIGIN = 'https://hailloe.github.io'

cache = {}  # path -> (time, status, body, content_type)


def read_state():
    try:
        with open(STATE, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return {'rev': 0, 'at': 0, 'data': None}


def write_state(data):
    old = read_state()
    os.makedirs(HISTORY, exist_ok=True)
    if old['data'] is not None:
        with open(os.path.join(HISTORY, f"{old['rev']:06d}.json"), 'w', encoding='utf-8') as f:
            json.dump(old, f, ensure_ascii=False)
        for name in sorted(os.listdir(HISTORY))[:-KEEP]:
            os.remove(os.path.join(HISTORY, name))
    new = {'rev': old['rev'] + 1, 'at': int(time.time() * 1000), 'data': data}
    tmp = STATE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(new, f, ensure_ascii=False)
    os.replace(tmp, STATE)
    return new


class Handler(BaseHTTPRequestHandler):
    def send(self, status, body, ctype='application/json; charset=utf-8', extra=None):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store' if self.path.startswith('/api/') else 'no-cache')
        if self.headers.get('Origin') == CORS_ORIGIN:
            self.send_header('Access-Control-Allow-Origin', CORS_ORIGIN)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, obj):
        self.send(status, json.dumps(obj, ensure_ascii=False).encode('utf-8'))

    def do_OPTIONS(self):
        self.send(204, b'', extra={
            'Access-Control-Allow-Methods': 'GET, PUT',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Allow-Private-Network': 'true',
        })

    def do_GET(self):
        if self.path.split('?')[0] == '/api/state':
            return self.send_json(200, read_state())
        self.proxy()

    def do_PUT(self):
        if self.path.split('?')[0] != '/api/state':
            return self.send_json(404, {'error': 'not found'})
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > MAX_BODY:
            return self.send_json(413, {'error': 'body size'})
        try:
            data = json.loads(self.rfile.read(n))['data']
            assert isinstance(data, dict) and isinstance(data.get('profiles'), dict)
        except Exception:
            return self.send_json(400, {'error': 'bad data'})
        new = write_state(data)
        self.send_json(200, {'rev': new['rev'], 'at': new['at']})

    def proxy(self):
        path = self.path if self.path != '/' else '/index.html'
        hit = cache.get(path)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return self.send(*hit[1:])
        try:
            req = urllib.request.Request(SITE + path, headers={'User-Agent': 'money-nas'})
            with urllib.request.urlopen(req, timeout=15) as r:
                got = (r.status, r.read(), r.headers.get('Content-Type', 'application/octet-stream'))
        except urllib.error.HTTPError as e:
            got = (e.code, f'{e.code}'.encode(), 'text/plain; charset=utf-8')
        except Exception:
            if hit:
                return self.send(*hit[1:])
            return self.send(502, '连不上 GitHub，稍后再试'.encode('utf-8'), 'text/plain; charset=utf-8')
        if got[0] == 200:
            cache[path] = (time.time(),) + got
        self.send(*got)

    def log_message(self, fmt, *args):
        pass


if __name__ == '__main__':
    os.makedirs(DATA_DIR, exist_ok=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
