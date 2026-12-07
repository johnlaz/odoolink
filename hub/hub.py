#!/usr/bin/env python3
"""OdooLink Phone Hub: one password-protected server for the phone page.

The phone never sees the Odoo, mail or Groq credentials: they live in this container's
environment. Only the calls listed below are possible, there is no delete, and the
desktop servers (open CORS, no password) are not started here.
Python standard library only.
"""
import base64, email, hashlib, hmac, html, json, os, re, secrets, socket, sys, threading, time
import urllib.error, urllib.request, xmlrpc.client
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, '..', 'app')
sys.path.insert(0, os.path.abspath(APP))
import imap_server as mail  # noqa: E402  (reuses the desktop mail reading code)

ENV = os.environ.get
PORT = int(ENV('HUB_PORT', '8790'))
DATA = ENV('HUB_DATA', '/data')
GROQ_URL = ENV('GROQ_URL', 'https://api.groq.com/openai/v1/chat/completions')
SESSION_DAYS = 30
MAX_BODY = 200_000

# ── Shared code ───────────────────────────────────────────────────────────────
# The phone runs the SAME matching, date, address and pricing code as the desktop app,
# cut out of app/index.html, so a fix there reaches the phone too.
SLICES = [
    ('const OEL_OWN_DOMAINS', '// ── Generate draft via Groq'),
    ('// ── Catalog search', '// ── Add product line'),
    ('function oelYmd(d) {', '\n}\n'),
    ('function cleanEmailBody(raw) {', '\n}\n'),
    ('function _oelFu(x) {', '\n}\n'),
    ('async function _oelEnsureOpportunity', 'async function odooExecute'),
    ('// Rental duration in days from', 'async function qbPrintQuote'),
    ('function _oelBuildNote(typeLabel', 'function _oelBuildNoteHtml'),
]


def build_lib():
    with open(os.path.join(APP, 'index.html'), 'rb') as f:
        src = f.read().decode('utf-8').replace('\r\n', '\n')
    out = []
    for start, end in SLICES:
        a = src.find(start)
        b = src.find(end, a + len(start)) if a >= 0 else -1
        if a < 0 or b < 0:
            raise RuntimeError('app/index.html no longer contains the block starting "%s"' % start)
        if end == '\n}\n':
            b += len(end)
        out.append(src[a:b])
    return '\n'.join(out)


# ── Login ─────────────────────────────────────────────────────────────────────
_secret = b''
_fails = {}
_fail_lock = threading.Lock()


def init_secret():
    global _secret
    path = os.path.join(DATA, 'secret')
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, secrets.token_bytes(32))
        os.close(fd)
    with open(path, 'rb') as f:
        # tied to the password: changing it signs every phone out
        _secret = hmac.new(f.read(), ENV('HUB_PASSWORD', '').encode(), hashlib.sha256).digest()


def make_token():
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    return exp + '.' + hmac.new(_secret, exp.encode(), hashlib.sha256).hexdigest()


def good_token(tok):
    exp, _, sig = str(tok or '').partition('.')
    if not exp.isdigit() or int(exp) < time.time():
        return False
    return hmac.compare_digest(sig.encode(), hmac.new(_secret, exp.encode(), hashlib.sha256).hexdigest().encode())


def locked_out(ip):
    now = time.time()
    with _fail_lock:
        for k in list(_fails):
            _fails[k] = [t for t in _fails[k] if now - t < 900]
            if not _fails[k]:
                del _fails[k]
        return len(_fails.get(ip, [])) >= 5 or sum(map(len, _fails.values())) >= 30


def note_fail(ip):
    with _fail_lock:
        _fails.setdefault(ip, []).append(time.time())


# ── Saved state (tags on inbox rows, your product corrections) ───────────────
_state_lock = threading.Lock()
TAGS = {'logged', 'quoted', 'crm', 'activity'}


def load_state():
    try:
        with open(os.path.join(DATA, 'state.json'), encoding='utf-8') as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault('tags', {})
    s.setdefault('aliases', {})
    return s


def change_state(fn):
    with _state_lock:
        s = load_state()
        fn(s)
        while len(s['tags']) > 3000:
            del s['tags'][next(iter(s['tags']))]
        tmp = os.path.join(DATA, 'state.tmp')
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(s, f)
        os.replace(tmp, os.path.join(DATA, 'state.json'))
        return s


# ── Odoo ──────────────────────────────────────────────────────────────────────
class Refused(Exception):
    pass


ALLOWED = {
    'res.partner': {'search_read', 'search', 'read', 'create'},
    'crm.lead': {'search_read', 'search', 'read', 'create', 'write'},
    'sale.order': {'search_read', 'read', 'create'},
    'sale.order.line': {'search_read', 'create'},
    'product.product': {'search_read', 'read'},
    'product.template': {'search_read', 'read'},
    'product.pricing': {'search_read'},
    'sale.temporal.recurrence': {'read'},
    'mail.activity': {'search_read'},
    'mail.activity.type': {'search_read'},
    'res.users': {'search_read'},
}
READS = {'search_read', 'search', 'read'}
_uid = {'v': None}
_source = {'v': None}


def odoo_base():
    return ENV('ODOO_URL', '').strip().rstrip('/')


def proxy(path):
    return xmlrpc.client.ServerProxy(odoo_base() + path, allow_none=True)


def odoo_uid():
    if not _uid['v']:
        u = proxy('/xmlrpc/2/common').authenticate(ENV('ODOO_DB', ''), ENV('ODOO_USER', ''), ENV('ODOO_API_KEY', ''), {})
        if not u:
            raise Refused('Odoo rejected the login. Check ODOO_DB, ODOO_USER and ODOO_API_KEY.')
        _uid['v'] = u
    return _uid['v']


def kw(model, method, args=None, kwargs=None):
    """Raw Odoo call. Reads are retried on gateway errors; writes never are."""
    for attempt in range(4):
        try:
            return proxy('/xmlrpc/2/object').execute_kw(
                ENV('ODOO_DB', ''), odoo_uid(), ENV('ODOO_API_KEY', ''), model, method, args or [], kwargs or {})
        except xmlrpc.client.ProtocolError as e:
            if method not in READS or e.errcode not in (429, 502, 503, 504) or attempt == 3:
                raise Refused('Odoo answered HTTP %s%s. Wait a few seconds and try again.' % (e.errcode, ' (too many requests)' if e.errcode == 429 else ''))
            time.sleep(2 * (attempt + 1))   # Odoo.com asks callers to slow down on 429
        except xmlrpc.client.Fault as e:
            lines = [x for x in str(e.faultString).strip().split('\n') if x.strip()]
            raise Refused((lines[-1] if lines else 'Odoo error')[:600])


def one_id(v):
    return v[0] if isinstance(v, list) and len(v) == 1 else v


def source_id():
    if not _source['v']:
        r = kw('utm.source', 'search_read', [[['name', '=', 'OdooLink']]], {'fields': ['id'], 'limit': 1})
        _source['v'] = r[0]['id'] if r else one_id(kw('utm.source', 'create', [{'name': 'OdooLink'}]))
    return _source['v']


def api_odoo(d):
    model, method = str(d.get('model')), str(d.get('method'))
    args, kwargs = d.get('args') or [], d.get('kwargs') or {}
    if method not in ALLOWED.get(model, ()):
        raise Refused('Not allowed from the phone: %s.%s' % (model, method))
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        raise Refused('Bad request')
    kwargs = {k: v for k, v in kwargs.items() if k in ('fields', 'limit', 'offset', 'order')}
    if method in READS:
        if model == 'res.users':
            kwargs['fields'] = ['id', 'name']
    elif method == 'create':
        if len(args) != 1 or not isinstance(args[0], dict):
            raise Refused('One record at a time')
        if model == 'crm.lead' and not args[0].get('source_id'):
            try:
                args = [dict(args[0], source_id=source_id())]
            except Refused:
                pass  # the source label is optional
        kwargs = {}
    elif method == 'write':
        if len(args) != 2 or not isinstance(args[1], dict) or set(args[1]) != {'expected_revenue'}:
            raise Refused('Only expected revenue can be changed from the phone')
        kwargs = {}
    return kw(model, method, args, kwargs)


NOTE_MODELS = {'res.partner', 'crm.lead', 'sale.order'}


def api_note(d):
    model, rid = str(d.get('model')), int(d.get('id') or 0)
    text, rich = str(d.get('text') or '').strip(), str(d.get('html') or '')
    if model not in NOTE_MODELS or rid <= 0 or not text:
        raise Refused('Nothing to log')
    vals = {'body': text, 'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'}
    msg = one_id(kw(model, 'message_post', [[rid]], vals))
    if isinstance(msg, dict):
        msg = msg.get('id')
    # Odoo escapes strings sent to message_post, so format the message we just made
    formatted = False
    if isinstance(msg, int) and msg > 0:
        body = rich or '<p>' + html.escape(text).replace('\n', '<br>') + '</p>'
        try:
            check = kw('mail.message', 'read', [[msg]], {'fields': ['res_id', 'model']})
            if check and check[0]['model'] == model and check[0]['res_id'] == rid:
                kw('mail.message', 'write', [[msg], {'body': body}])
                formatted = True
        except Refused:
            pass  # the note is saved either way, just as plain text
    return {'id': msg, 'formatted': formatted}


def api_activity(d):
    model, rid = str(d.get('model')), int(d.get('id') or 0)
    summary, due = str(d.get('summary') or '').strip(), str(d.get('date') or '')
    if model not in NOTE_MODELS or rid <= 0 or not summary:
        raise Refused('Pick a record and write a summary')
    try:
        date.fromisoformat(due)
    except ValueError:
        raise Refused('Pick a due date')
    models = kw('ir.model', 'search', [[['model', '=', model]]])
    if not models:
        raise Refused('Odoo does not know ' + model)
    type_id = int(d.get('type_id') or 0)
    if not type_id:
        found = kw('mail.activity.type', 'search', [[['category', '=', 'default']]])
        type_id = found[0] if found else 0
    vals = {'res_model_id': models[0], 'res_id': rid, 'user_id': int(d.get('user_id') or 0) or odoo_uid(),
            'date_deadline': due, 'summary': summary[:200]}
    if d.get('note'):
        vals['note'] = html.escape(str(d['note'])).replace('\n', '<br>')
    if type_id:
        vals['activity_type_id'] = type_id
    return {'id': one_id(kw('mail.activity', 'create', [vals]))}


# ── Mail (read only) ──────────────────────────────────────────────────────────
def mail_config():
    cfg = {'host': ENV('IMAP_HOST', 'imap.mail.yahoo.com'), 'port': ENV('IMAP_PORT', '993'),
           'email': ENV('IMAP_EMAIL', ''), 'password': ENV('IMAP_PASSWORD', '')}
    if not cfg['email'] or not cfg['password']:
        raise Refused('Mail is not set up: fill in IMAP_EMAIL and IMAP_PASSWORD in the stack.')
    return cfg


def api_inbox(d):
    limit = max(1, min(int(d.get('limit') or 30), 150))

    def work(conn):
        res = mail.browse_fast(conn, 'INBOX', limit, False, 0)
        return res or []
    return {'emails': mail.with_conn(mail_config(), work)}


def api_body(d):
    uid = str(d.get('uid') or '')
    if not uid.isdigit():
        raise Refused('Bad email id')

    def work(conn):
        conn.select('INBOX', readonly=True)
        status, data = conn.uid('fetch', uid.encode(), '(BODY.PEEK[])')
        if status != 'OK' or not data or not isinstance(data[0], tuple):
            return None
        return mail.get_text_body(email.message_from_bytes(data[0][1]))
    body = mail.with_conn(mail_config(), work)
    if body is None:
        raise Refused('That email is no longer in the inbox')
    return {'body': body}


# ── AI ────────────────────────────────────────────────────────────────────────
def api_ai(d):
    key = ENV('GROQ_API_KEY', '')
    if not key:
        raise Refused('AI is not set up: fill in GROQ_API_KEY in the stack.')
    prompt = str(d.get('prompt') or '')[:30_000]
    payload = {'model': ENV('GROQ_MODEL') or 'qwen/qwen3.8-27b', 'reasoning_effort': 'none',
               'reasoning_format': 'hidden', 'temperature': 0,
               'max_tokens': max(50, min(int(d.get('max_tokens') or 400), 1500)),
               'messages': [{'role': 'user', 'content': prompt}]}

    def send(p):
        req = urllib.request.Request(GROQ_URL, data=json.dumps(p).encode(), headers={
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key, 'User-Agent': 'OdooLink-Hub'})
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.load(r)
    try:
        try:
            out = send(payload)
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            # models without reasoning controls refuse those two settings
            payload.pop('reasoning_effort'); payload.pop('reasoning_format')
            out = send(payload)
    except urllib.error.HTTPError as e:
        raise Refused('Groq answered HTTP %s' % e.code)
    except (urllib.error.URLError, socket.timeout) as e:
        raise Refused('Could not reach Groq: %s' % getattr(e, 'reason', e))
    return {'text': (out.get('choices') or [{}])[0].get('message', {}).get('content', '').strip()}


def api_me(_):
    s = load_state()
    return {'uid': odoo_uid(), 'url': odoo_base(), 'user': ENV('ODOO_USER', ''), 'tags': s['tags'], 'aliases': s['aliases']}


def api_tag(d):
    key, tag = str(d.get('key') or '')[:300], d.get('tag')
    if not key or tag not in TAGS:
        raise Refused('Bad tag')

    def add(s):
        cur = s['tags'].pop(key, [])
        s['tags'][key] = sorted(set(cur) | {tag})
    return {'tags': change_state(add)['tags']}


def api_alias(d):
    key, pid, name = str(d.get('key') or '')[:300], int(d.get('id') or 0), str(d.get('name') or '')[:300]
    if not key or pid <= 0:
        raise Refused('Bad product')
    change_state(lambda s: s['aliases'].__setitem__(key, {'id': pid, 'name': name}))
    return {'ok': True}


ROUTES = {'/api/me': api_me, '/api/odoo': lambda d: {'result': api_odoo(d)}, '/api/note': api_note,
          '/api/activity': api_activity, '/api/inbox': api_inbox, '/api/body': api_body,
          '/api/ai': api_ai, '/api/tag': api_tag, '/api/alias': api_alias}


STATIC = {'/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json'), '/sw.js': ('sw.js', 'text/javascript'),
          '/icon-192.png': ('icon-192.png', 'image/png'), '/icon-512.png': ('icon-512.png', 'image/png'),
          '/icon-maskable.png': ('icon-maskable.png', 'image/png')}


# ── Web server ────────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    server_version = 'OdooLinkHub'
    sys_version = ''
    timeout = 90

    def log_message(self, fmt, *args):
        sys.stderr.write('%s %s\n' % (self.client_address[0], fmt % args))

    def send(self, code, body, ctype='application/json', extra=()):
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def signed_in(self):
        m = re.search(r'(?:^|;\s*)oelhub=([^;]+)', self.headers.get('Cookie', ''))
        return bool(m) and good_token(m.group(1))

    def cookie(self, value, age):
        secure = '; Secure' if self.headers.get('X-Forwarded-Proto') == 'https' else ''
        return ('Set-Cookie', 'oelhub=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict%s' % (value, age, secure))

    def do_GET(self):
        path = self.path.split('?')[0]
        if path in ('/', '/index.html'):
            with open(os.path.join(HERE, 'phone.html'), 'rb') as f:
                return self.send(200, f.read(), 'text/html; charset=utf-8')
        if path == '/lib.js':
            return self.send(200, self.server.lib, 'text/javascript; charset=utf-8')
        if path in STATIC:
            name, ctype = STATIC[path]
            with open(os.path.join(HERE, 'static', name), 'rb') as f:
                return self.send(200, f.read(), ctype)
        if path == '/health':
            return self.send(200, {'ok': True, 'build': mail.BUILD})
        self.send(404, {'error': 'Not found'})

    do_HEAD = do_GET

    def do_POST(self):
        path = self.path.split('?')[0]
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n < 0 or n > MAX_BODY:
                return self.send(413, {'error': 'Too large'})
            # JSON only: another website cannot send this type without permission we never give
            if not self.headers.get('Content-Type', '').startswith('application/json'):
                return self.send(415, {'error': 'JSON only'})
            data = json.loads(self.rfile.read(n) or b'{}')
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self.send(400, {'error': 'Bad request'})
        if path == '/api/login':
            ip = self.client_address[0]
            if locked_out(ip):
                return self.send(429, {'error': 'Too many wrong passwords. Wait 15 minutes.'})
            if not hmac.compare_digest(str(data.get('password', '')).encode(), ENV('HUB_PASSWORD', '').encode()):
                note_fail(ip)
                time.sleep(1)
                return self.send(401, {'error': 'Wrong password'})
            return self.send(200, {'ok': True}, extra=[self.cookie(make_token(), SESSION_DAYS * 86400)])
        if path == '/api/logout':
            return self.send(200, {'ok': True}, extra=[self.cookie('', 0)])
        if not self.signed_in():
            return self.send(401, {'error': 'Sign in'})
        fn = ROUTES.get(path)
        if not fn:
            return self.send(404, {'error': 'Not found'})
        try:
            self.send(200, fn(data))
        except Refused as e:
            self.send(400, {'error': str(e)})
        except Exception as e:  # report it instead of dropping the connection
            self.log_message('error in %s: %r', path, e)
            self.send(502, {'error': ('%s: %s' % (type(e).__name__, e))[:400]})


def main():
    pw = ENV('HUB_PASSWORD', '')
    if len(pw) < 12 or pw.lower().startswith('change'):
        sys.exit('Set HUB_PASSWORD to your own password of at least 12 characters, then restart.')
    missing = [k for k in ('ODOO_URL', 'ODOO_DB', 'ODOO_USER', 'ODOO_API_KEY') if not ENV(k)]
    if missing:
        sys.exit('Missing settings: ' + ', '.join(missing))
    os.makedirs(DATA, exist_ok=True)
    init_secret()
    socket.setdefaulttimeout(60)
    server = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    server.lib = build_lib()
    print('OdooLink Phone Hub %s listening on port %d' % (mail.BUILD, PORT), flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
