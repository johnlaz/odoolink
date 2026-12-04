#!/usr/bin/env python3
"""
Odoo Email Link - Lead Capture Server
Runs on http://localhost:7843
Start with: python imap_server.py

Also auto-starts server.py (CORS proxy on port 7842) if not already running.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
import json, imaplib, email, ssl, sys, os, subprocess, time, threading, re
import urllib.request as _req
import urllib.error   as _err
from email.header import decode_header
from datetime import datetime, timedelta

PORT       = 7843
PROXY_PORT = 7842
GROQ_ENDPOINT = 'https://api.groq.com/openai/v1/chat/completions'
GROQ_MODEL    = 'llama-3.3-70b-versatile'
BUILD         = '15.85'   # keep equal to <meta name="oel-version"> in index.html

# ─── Scan progress (polled via GET /status) ───────────────────────────────────

_lock     = threading.Lock()
_progress = {'running': False, 'stage': 'idle', 'total': 0,
             'scanned': 0, 'matched': 0, 'message': '', 'ts': 0}
_cancel_requested = False

def sp(**kw):
    with _lock:
        kw['ts'] = time.time()
        _progress.update(kw)

def gp():
    with _lock:
        return dict(_progress)

# ─── Email helpers ────────────────────────────────────────────────────────────

def decode_mime(value):
    if not value:
        return ''
    parts = decode_header(value)
    out = []
    for raw, enc in parts:
        if isinstance(raw, bytes):
            out.append(raw.decode(enc or 'utf-8', errors='replace'))
        else:
            out.append(str(raw))
    return ' '.join(out)

def strip_html(text):
    import html as _html
    # Preserve angle-bracket email addresses BEFORE stripping tags
    text = re.sub(r'<([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})>',
                  r'[\1]', text)
    text = re.sub(r'<(style|script)[^>]*>.*?</\1>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'</t[dh]>', '\t', text, flags=re.IGNORECASE)   # keep table label and value apart
    text = re.sub(r'<(br|p|div|tr|li|h[1-6])\b[^>]*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</(p|div|tr|li|h[1-6])>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = _html.unescape(text).replace('\xa0', ' ')
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

def _decode_part(part):
    payload = part.get_payload(decode=True)
    if payload is None:
        return ''
    return payload.decode(part.get_content_charset() or 'utf-8', errors='replace')

def get_text_body(msg):
    """Extract readable text from a message, including forwarded/attached messages.
    Collects EVERY text/plain and text/html part (not just the first), then keeps whichever
    version has more real content. Fixes forwards where the first text part is an empty stub."""
    plains, htmls = [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ct = part.get_content_type()
        cd = str(part.get('Content-Disposition', ''))
        if 'attachment' in cd and not part.get_filename() is None and ct not in ('text/plain', 'text/html'):
            continue
        if ct == 'text/plain':
            t = _decode_part(part)
            if t.strip():
                plains.append(t.strip())
        elif ct == 'text/html':
            t = strip_html(_decode_part(part))
            if t.strip():
                htmls.append(t.strip())
    plain = '\n\n'.join(plains)
    html = '\n\n'.join(htmls)
    # Prefer plain text unless the HTML version clearly carries more content
    if plain and (not html or len(plain) >= 0.6 * len(html)):
        return plain
    return html or plain

# ─── IMAP ─────────────────────────────────────────────────────────────────────

def connect_imap(config):
    ctx  = ssl.create_default_context()
    conn = imaplib.IMAP4_SSL(config['host'], int(config.get('port', 993)), ssl_context=ctx)
    conn.login(config['email'], config['password'])
    return conn

# ─── Connection reuse ─────────────────────────────────────────────────────────
# Logging in to Turbify is the slowest part of every inbox load, so keep one logged-in
# connection per account and reuse it. imaplib is not thread-safe, so each account
# has a lock; if the server dropped the connection we reconnect once and retry.
_POOL = {}
_POOL_LOCK = threading.Lock()

def with_conn(config, fn):
    key = (config.get('host', ''), config.get('email', ''))
    with _POOL_LOCK:
        entry = _POOL.setdefault(key, {'lock': threading.Lock(), 'conn': None, 'pw': None})
    with entry['lock']:
        last = None
        for attempt in (0, 1):
            try:
                if entry['conn'] is None or entry['pw'] != config.get('password'):
                    if entry['conn'] is not None:
                        try: entry['conn'].logout()
                        except Exception: pass
                    entry['conn'] = connect_imap(config)
                    entry['pw'] = config.get('password')
                return fn(entry['conn'])
            except (imaplib.IMAP4.abort, OSError, ssl.SSLError, EOFError) as e:
                last = e
                try: entry['conn'].logout()
                except Exception: pass
                entry['conn'] = None
        raise last

_FETCH_SPEC = '(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE)])'

def _parse_header_fetch(data):
    """Turn one batched FETCH response into email dicts (newest first)."""
    recs, cur = [], None
    for item in data or []:
        if isinstance(item, tuple):
            prefix = item[0].decode('utf-8', 'ignore') if isinstance(item[0], bytes) else str(item[0])
            cur = {'prefix': prefix, 'raw': item[1]}
            recs.append(cur)
        elif isinstance(item, bytes) and cur is not None:
            cur['prefix'] += ' ' + item.decode('utf-8', 'ignore')   # UID/FLAGS sometimes arrive after the literal
    out = []
    for r in recs:
        mu = re.search(r'UID (\d+)', r['prefix'])
        if not mu:
            continue
        mf = re.search(r'FLAGS \(([^)]*)\)', r['prefix'])
        flags = mf.group(1) if mf else ''
        hdr = email.message_from_bytes(r['raw'] or b'')
        sender = decode_mime(hdr.get('From', ''))
        em = re.search(r'<([^>]+)>', sender)
        out.append({
            'uid':              mu.group(1),
            'subject':          decode_mime(hdr.get('Subject', '')),
            'sender':           sender,
            'sender_email':     em.group(1) if em else sender,
            'date':             hdr.get('Date', ''),
            'flagged':          '\\Flagged' in flags,
            'unread':           '\\Seen' not in flags,
            'list_unsubscribe': hdr.get('List-Unsubscribe', ''),
        })
    out.sort(key=lambda e: int(e['uid']), reverse=True)
    return out

def browse_fast(conn, folder, limit, flagged_only, since_uid):
    """Newest `limit` headers in ONE round trip (no whole-mailbox search, no per-message fetch)."""
    status, count_data = conn.select(folder, readonly=True)
    if status != 'OK':
        return None
    n = int(count_data[0]) if count_data and count_data[0] else 0
    if n == 0:
        return None
    if flagged_only:
        st, u = conn.uid('search', None, 'FLAGGED')
        uids = (u[0].split() if st == 'OK' and u and u[0] else [])[-limit:]
        if not uids:
            return []
        st, data = conn.uid('fetch', b','.join(uids), _FETCH_SPEC)
    elif since_uid:
        st, data = conn.uid('fetch', ('%d:*' % (since_uid + 1)).encode(), _FETCH_SPEC)
    else:
        st, data = conn.fetch(('%d:%d' % (max(1, n - limit + 1), n)).encode(), _FETCH_SPEC)
    if st != 'OK':
        return []
    emails = _parse_header_fetch(data)
    if since_uid:   # IMAP returns the last message even when nothing is newer
        emails = [e for e in emails if int(e['uid']) > since_uid]
    return emails

def imap_test(config):
    try:
        conn = connect_imap(config)
        status, data = conn.select('INBOX', readonly=True)
        count = int(data[0]) if status == 'OK' else 0
        conn.logout()
        return {'ok': True, 'message': f'Connected. {count} messages in INBOX.'}
    except imaplib.IMAP4.error as e:
        return {'ok': False, 'message': f'IMAP auth error: {e}'}
    except Exception as e:
        return {'ok': False, 'message': str(e)}

# ─── Groq extraction ──────────────────────────────────────────────────────────

def groq_extract(body_text, ai_hint='', groq_key=''):
    """Call Groq to extract lead fields from email body. Returns dict."""
    if not groq_key:
        return {'customer_name':'', 'phone':'', 'email':'', 'notes':'',
                'error': 'No Groq key — add it in Step 1 credentials'}

    hint = f'\n\nNote: {ai_hint}' if ai_hint else ''
    system_msg = (
        'You are a lead data extractor. Read the email and return ONLY a JSON object '
        'with exactly these keys: "customer_name", "phone", "email", "notes". '
        'customer_name: full name of the caller or customer (often in ALL CAPS in call alerts). '
        'phone: phone number exactly as shown. '
        'email: email address if present, else empty string. '
        'notes: 1-3 sentence summary of why they called or what they need. '
        'If a field is not found use an empty string. '
        'Return ONLY the raw JSON — no markdown, no backticks, no explanation.' + hint
    )

    payload = json.dumps({
        'model': GROQ_MODEL,
        'max_tokens': 400,
        'temperature': 0,
        'messages': [
            {'role': 'system', 'content': system_msg},
            {'role': 'user',   'content': body_text[:6000]},
        ]
    }).encode()

    request = _req.Request(GROQ_ENDPOINT, data=payload, headers={
        'Content-Type':  'application/json',
        'Authorization': f'Bearer {groq_key}',
        'User-Agent':    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept':        'application/json',
    })
    try:
        with _req.urlopen(request, timeout=25) as resp:
            data = json.loads(resp.read())
        raw = data['choices'][0]['message']['content'].strip()
        # Strip accidental markdown fences
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
        result = json.loads(raw.strip())
        result.setdefault('customer_name', '')
        result.setdefault('phone', '')
        result.setdefault('email', '')
        result.setdefault('notes', '')
        return result
    except _err.HTTPError as e:
        body = e.read().decode(errors='replace')
        return {'customer_name':'','phone':'','email':'','notes':'',
                'error': f'Groq HTTP {e.code}: {body[:200]}'}
    except Exception as e:
        return {'customer_name':'','phone':'','email':'','notes':'',
                'error': str(e)}

# ─── Main scan ────────────────────────────────────────────────────────────────

def imap_fetch(config, specs, days=14):
    """
    Two-pass IMAP scan. Returns matched emails with full body text.
    Groq extraction happens in the browser after this returns.
    """
    sp(running=True, stage='connecting', total=0, scanned=0, matched=0,
       message='Connecting to mailbox…')
    results       = []
    seen_subjects = []
    total         = 0
    candidates    = []

    try:
        conn = connect_imap(config)
        conn.select('INBOX', readonly=True)

        since_date = (datetime.now() - timedelta(days=int(days))).strftime('%d-%b-%Y')
        sp(stage='searching', message=f'Searching inbox since {since_date}…')
        status, uids = conn.uid('search', None, f'SINCE {since_date}')
        if status != 'OK' or not uids[0]:
            conn.logout()
            sp(running=False, stage='done', message='No messages in date window.')
            return {'leads': [], 'debug': {'total': 0, 'candidates': 0, 'seen_subjects': []}}

        uid_list = uids[0].split()
        total_raw = len(uid_list)

        # Yahoo IMAP sometimes ignores SINCE — apply a Python-side date cutoff too
        cutoff_dt = datetime.now() - timedelta(days=int(days))
        sp(stage='headers', total=total_raw, scanned=0,
           message=f'Found {total_raw} messages — applying {days}-day date filter…')

        # Validate specs have at least one filter
        for spec in specs:
            if not any([spec.get('subject_contains','').strip(), spec.get('subject_exact','').strip(),
                        spec.get('from_contains','').strip(),    spec.get('from_domain','').strip(),
                        spec.get('from_exact','').strip()]):
                err = f'Spec "{spec.get("name","?")}" has no Subject or Sender filter. Add one and save.'
                sp(running=False, stage='error', message=err)
                return {'leads': [{'error': err}], 'debug': {}}

        # ── Pass 1: headers only ────────────────────────────────────────────
        candidates   = []
        filtered_out = 0
        from email.utils import parsedate_to_datetime as _parse_dt
        import datetime as _dt

        for i, uid in enumerate(uid_list):
            global _cancel_requested
            if _cancel_requested:
                _cancel_requested = False
                conn.logout()
                sp(running=False, stage='done', message='Scan cancelled by user.')
                return {'leads': [], 'debug': {'total': total_raw, 'candidates': 0, 'seen_subjects': seen_subjects}}
            sp(scanned=i+1, message=f'Scanning headers… {i+1} / {total_raw}')
            status, data = conn.uid('fetch', uid, '(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])')
            if status != 'OK' or not data or data[0] is None:
                continue
            raw_hdr  = data[0][1] if isinstance(data[0], tuple) else b''
            hdr      = email.message_from_bytes(raw_hdr)
            subject  = decode_mime(hdr.get('Subject', ''))
            sender   = decode_mime(hdr.get('From', ''))
            date_str = hdr.get('Date', '')

            # Python-side date check — Yahoo IMAP SINCE is unreliable
            try:
                email_dt = _parse_dt(date_str)
                if email_dt.tzinfo is not None:
                    cutoff_aware = cutoff_dt.replace(tzinfo=_dt.timezone.utc)
                    if email_dt < cutoff_aware:
                        filtered_out += 1
                        continue
                elif email_dt.replace(tzinfo=None) < cutoff_dt:
                    filtered_out += 1
                    continue
            except Exception:
                pass  # unparseable date — include the email

            if len(seen_subjects) < 10:
                em = re.search(r'<([^>]+)>', sender)
                seen_subjects.append({
                    'subject':      subject,
                    'sender':       sender,
                    'sender_email': em.group(1) if em else sender,
                    'date':         date_str,
                })

            matched = []
            for spec in specs:
                subj_norm  = ' '.join(subject.split()).lower()
                subj_clean = re.sub(r'^(re|fwd|fw|aw):\s*', '', subj_norm, flags=re.IGNORECASE)
                sender_norm = sender.lower().strip()
                em2 = re.search(r'<([^>]+)>', sender)
                sender_email = em2.group(1).lower() if em2 else sender_norm

                subj_ok = True
                if spec.get('subject_exact'):
                    n = spec['subject_exact'].lower().strip()
                    subj_ok = n == subj_norm or n == subj_clean
                elif spec.get('subject_contains'):
                    n = spec['subject_contains'].lower().strip()
                    subj_ok = n in subj_norm or n in subj_clean

                from_ok = True
                if spec.get('from_exact'):
                    n = spec['from_exact'].lower().strip()
                    from_ok = n in sender_norm or n in sender_email
                elif spec.get('from_domain'):
                    d = spec['from_domain'].lstrip('@').lower().strip()
                    from_ok = f'@{d}' in sender_norm or f'@{d}' in sender_email
                elif spec.get('from_contains'):
                    n = spec['from_contains'].lower().strip()
                    from_ok = n in sender_norm or n in sender_email

                if subj_ok and from_ok:
                    matched.append(spec)

            if matched:
                candidates.append((uid, subject, sender, date_str, matched))
                sp(matched=len(candidates))  # update counter immediately as each match is found

        total = total_raw - filtered_out  # emails actually within date window
        n = len(candidates)
        sp(stage='bodies', matched=n,
           message=f'{n} match{"es" if n!=1 else ""} — fetching bodies…')

        # ── Pass 2: fetch body, return for browser to send to Groq ──────────
        for i, (uid, subject, sender, date_str, matched_specs) in enumerate(candidates):
            sp(message=f'Fetching body {i+1} of {n}…')
            status, data = conn.uid('fetch', uid, '(RFC822)')
            if status != 'OK' or not data or data[0] is None:
                continue
            msg  = email.message_from_bytes(data[0][1])
            body = get_text_body(msg)

            # One result per email — use first spec that passes body_contains filter
            spec = next(
                (s for s in matched_specs
                 if not s.get('body_contains') or s['body_contains'].lower() in body.lower()),
                matched_specs[0]
            )
            results.append({
                'uid':          uid.decode(),
                'spec_id':      spec.get('id', ''),
                'spec_name':    spec.get('name', ''),
                'spec_tag':     spec.get('tag', ''),
                'user_id':      spec.get('user_id'),
                'ai_hint':      spec.get('ai_hint', ''),
                'subject':      subject,
                'sender':       sender,
                'date':         date_str,
                'body':         body[:6000],
                'body_snippet': body[:400].strip(),
                'fields':       {},
            })
            # Update matched count in real time so progress bar reflects it
            sp(matched=len(results))

        conn.logout()
        sp(running=False, stage='done',
           message=f'Done — {len(results)} match{"es" if len(results)!=1 else ""} fetched. Running AI extraction…')

    except Exception as e:
        sp(running=False, stage='error', message=str(e))
        return {'leads': [{'error': str(e)}], 'debug': {}}

    return {
        'leads': results,
        'debug': {'total': total, 'candidates': len(candidates), 'seen_subjects': seen_subjects},
    }

# ─── HTTP handler ─────────────────────────────────────────────────────────────

class IMAPHandler(BaseHTTPRequestHandler):

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin',  '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')

    def _json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self._cors()
        self.send_header('Content-Type',  'application/json')
        self.send_header('Content-Length', len(body))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get('Content-Length', 0))
        try:
            return json.loads(self.rfile.read(length))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/ping':
            self._json({'ok': True, 'service': 'imap_server', 'port': PORT, 'build': BUILD})
        elif path == '/status':
            self._json(gp())
        else:
            self._json({'error': 'Not found'}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        data = self._read_body()

        if path == '/test':
            self._json(imap_test(data.get('config', data)))

        elif path == '/cancel':
            global _cancel_requested
            _cancel_requested = True
            sp(message='Cancelling…')
            self._json({'ok': True})

        elif path == '/test-groq':
            key    = data.get('groq_key', '')
            result = groq_extract('Test email body: Name is John Smith, phone (305) 555-1234.', groq_key=key)
            self._json(result)

        elif path == '/browse':
            # Return the newest N email headers. Optional since_uid = only mail newer than that UID (auto-check).
            config       = data.get('config', {})
            limit        = int(data.get('limit', 30))
            flagged_only = bool(data.get('flagged_only', False))
            since_uid    = int(data.get('since_uid') or 0)
            if not config.get('email') or not config.get('password'):
                self._json({'error': 'Missing IMAP credentials'}, 400)
                return
            t0 = time.time()
            try:
                explicit_folder = data.get('folder', '').strip()
                folders_to_try = [explicit_folder] if explicit_folder else \
                    ['INBOX', '"[Gmail]/All Mail"', '[Gmail]/All Mail', 'INBOX.Inbox', 'Inbox']

                def work(conn):
                    for folder in folders_to_try:
                        try:
                            res = browse_fast(conn, folder, limit, flagged_only, since_uid)
                        except imaplib.IMAP4.abort:
                            raise
                        except Exception:
                            continue
                        if res is not None:
                            return folder, res
                    return None, []

                selected_folder, emails = with_conn(config, work)
                self._json({'emails': emails, 'flagged_only': flagged_only,
                            'total_found': len(emails), 'folder': selected_folder,
                            'incremental': bool(since_uid),
                            'ms': int((time.time() - t0) * 1000)})
            except Exception as e:
                self._json({'error': str(e)})

        elif path == '/headers':
            # Fetch full headers for a single email (for unsubscribe detection)
            config = data.get('config', {})
            uid    = data.get('uid', '')
            if not config.get('email') or not config.get('password') or not uid:
                self._json({'error': 'Missing params'}, 400)
                return
            try:
                conn = connect_imap(config)
                conn.select('INBOX', readonly=True)
                status, data2 = conn.uid('fetch', uid.encode(), '(BODY.PEEK[HEADER])')
                if status != 'OK' or not data2 or data2[0] is None:
                    conn.logout()
                    self._json({'error': 'Email not found'})
                    return
                raw_hdr = data2[0][1] if isinstance(data2[0], tuple) else b''
                hdr = email.message_from_bytes(raw_hdr)
                unsub  = hdr.get('List-Unsubscribe', '')
                sender = decode_mime(hdr.get('From', ''))
                em     = re.search(r'<([^>]+)>', sender)
                conn.logout()
                self._json({
                    'list_unsubscribe': unsub,
                    'sender':           sender,
                    'sender_email':     em.group(1) if em else sender,
                    'subject':          decode_mime(hdr.get('Subject', '')),
                })
            except Exception as e:
                self._json({'error': str(e)})

        elif path == '/body':
            # Fetch full body for a single email by UID
            config = data.get('config', {})
            uid    = data.get('uid', '')
            if not config.get('email') or not config.get('password') or not uid:
                self._json({'error': 'Missing params'}, 400)
                return
            try:
                def work(conn):
                    conn.select('INBOX', readonly=True)
                    status, data2 = conn.uid('fetch', uid.encode(), '(BODY.PEEK[])')
                    if status != 'OK' or not data2 or data2[0] is None or not isinstance(data2[0], tuple):
                        return None
                    return get_text_body(email.message_from_bytes(data2[0][1]))
                body = with_conn(config, work)
                if body is None:
                    self._json({'error': 'Email not found'})
                    return
                self._json({'body': body})
            except Exception as e:
                self._json({'error': str(e)})

        elif path == '/flag':
            # Mark one email read/unread on the server, then READ THE FLAGS BACK to prove it stuck
            config = data.get('config', {})
            uid    = str(data.get('uid', '')).strip()
            seen   = bool(data.get('seen', True))
            folder = (data.get('folder') or 'INBOX').strip() or 'INBOX'
            if not config.get('email') or not config.get('password') or not uid.isdigit():
                self._json({'error': 'Missing params'}, 400)
                return
            try:
                def work(conn):
                    st, resp = conn.select(folder, readonly=False)
                    if st != 'OK':
                        raise RuntimeError('Could not open folder ' + folder)
                    st, resp = conn.uid('store', uid.encode(), '+FLAGS' if seen else '-FLAGS', '(\\Seen)')
                    if st != 'OK':
                        raise RuntimeError('Server refused the flag change: ' + str(resp))
                    st, resp = conn.uid('fetch', uid.encode(), '(FLAGS)')
                    flags = ''
                    for item in (resp or []):
                        raw = item[0] if isinstance(item, tuple) else item
                        if isinstance(raw, bytes):
                            m = re.search(rb'FLAGS \(([^)]*)\)', raw)
                            if m:
                                flags = m.group(1).decode('utf-8', 'ignore')
                    if flags == '' and not any(isinstance(i, (bytes, tuple)) and b'FLAGS' in (i[0] if isinstance(i, tuple) else i) for i in (resp or [])):
                        raise RuntimeError('Email UID %s not found in %s' % (uid, folder))
                    now_seen = '\\Seen' in flags
                    if now_seen != seen:
                        raise RuntimeError('Server accepted the command but the email is still %s (flags: %s)' % ('read' if now_seen else 'unread', flags or 'none'))
                    return flags
                flags = with_conn(config, work)
                self._json({'ok': True, 'uid': uid, 'seen': seen, 'flags': flags})
            except Exception as e:
                self._json({'error': str(e)})

        elif path == '/trash':
            # Move one email to the Trash folder (copy, flag deleted, expunge that one message)
            config = data.get('config', {})
            uid    = str(data.get('uid', '')).strip()
            folder = (data.get('folder') or 'INBOX').strip() or 'INBOX'
            if not config.get('email') or not config.get('password') or not uid.isdigit():
                self._json({'error': 'Missing params'}, 400)
                return
            try:
                def work(conn):
                    # find the Trash folder: special-use flag first, then common names
                    trash = None
                    st, lst = conn.list()
                    names = []
                    if st == 'OK':
                        for f in lst or []:
                            if not f:
                                continue
                            line = f.decode('utf-8', 'ignore') if isinstance(f, bytes) else str(f)
                            m = re.search(r'"([^"]+)"\s*$', line) or re.search(r'(\S+)\s*$', line)
                            if not m:
                                continue
                            name = m.group(1)
                            names.append(name)
                            if '\\Trash' in line and not trash:
                                trash = name
                    if not trash:
                        lower = {n.lower(): n for n in names}
                        for cand in ('trash', 'inbox.trash', 'deleted items', 'deleted', 'deleted messages', '[gmail]/trash', 'bin'):
                            if cand in lower:
                                trash = lower[cand]
                                break
                    if not trash:
                        raise RuntimeError('Could not find a Trash folder (folders: ' + ', '.join(names[:12]) + ')')
                    if trash.lower() == folder.lower():
                        raise RuntimeError('This email is already in the Trash folder')
                    st, _ = conn.select(folder, readonly=False)
                    if st != 'OK':
                        raise RuntimeError('Could not open folder ' + folder)
                    q = ('"%s"' % trash) if (' ' in trash and not trash.startswith('"')) else trash
                    st, resp = conn.uid('copy', uid.encode(), q)
                    if st != 'OK':
                        raise RuntimeError('Copy to Trash failed: ' + str(resp))
                    st, resp = conn.uid('store', uid.encode(), '+FLAGS', '(\\Deleted)')
                    if st != 'OK':
                        raise RuntimeError('Could not flag the original as deleted: ' + str(resp))
                    caps = [c.upper() if isinstance(c, str) else c.decode().upper() for c in (getattr(conn, 'capabilities', ()) or ())]
                    if 'UIDPLUS' in caps:
                        conn.uid('expunge', uid.encode())      # removes only this message
                    else:
                        conn.expunge()
                    return trash
                trash = with_conn(config, work)
                self._json({'ok': True, 'uid': uid, 'trash': trash})
            except Exception as e:
                self._json({'error': str(e)})

        elif path == '/folders':
            # List available IMAP folders for a given account
            config = data.get('config', {})
            if not config.get('email') or not config.get('password'):
                self._json({'error': 'Missing credentials'}, 400)
                return
            try:
                conn = connect_imap(config)
                status, folder_list = conn.list()
                conn.logout()
                folders = []
                if status == 'OK':
                    for f in folder_list:
                        if f:
                            # Parse folder name from response like: (\HasNoChildren) "/" "INBOX"
                            decoded = f.decode('utf-8', errors='ignore') if isinstance(f, bytes) else str(f)
                            # Extract folder name — last quoted or unquoted token
                            m = re.search(r'"([^"]+)"\s*$', decoded) or re.search(r'(\S+)\s*$', decoded)
                            if m:
                                folders.append(m.group(1))
                self._json({'folders': folders})
            except Exception as e:
                self._json({'error': str(e)})

        elif path == '/scrape':
            url     = data.get('url', '').strip()
            timeout = int(data.get('timeout', 15))
            if not url:
                self._json({'error': 'No URL provided'}, 400)
                return
            try:
                import urllib.request as _ureq
                req = _ureq.Request(url, headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                    'Accept-Language': 'en-US,en;q=0.9',
                })
                with _ureq.urlopen(req, timeout=timeout) as resp:
                    raw_bytes = resp.read(1024 * 512)  # cap at 512KB
                    charset = 'utf-8'
                    ct = resp.headers.get('Content-Type', '')
                    if 'charset=' in ct:
                        charset = ct.split('charset=')[-1].split(';')[0].strip()
                    raw_html = raw_bytes.decode(charset, errors='replace')

                # Strip to plain text
                clean = strip_html(raw_html)
                # Remove excessive blank lines
                lines = [l.strip() for l in clean.split('\n') if l.strip()]
                clean_text = '\n'.join(lines)

                self._json({
                    'ok':   True,
                    'text': clean_text[:40000],  # cap for Groq
                    'len':  len(clean_text),
                    'url':  url,
                })
            except Exception as e:
                self._json({'ok': False, 'error': str(e), 'text': '', 'len': 0, 'url': url})

        elif path == '/fetch':
            config   = data.get('config', {})
            specs    = data.get('specs', [])
            days     = data.get('days', 14)
            if not config.get('email') or not config.get('password'):
                self._json({'error': 'Missing IMAP credentials'}, 400)
                return
            # groq_key no longer used server-side — browser calls Groq directly
            result_box = [None]
            def run(): result_box[0] = imap_fetch(config, specs, days)
            t = threading.Thread(target=run, daemon=True)
            t.start()
            t.join(timeout=480)
            if t.is_alive():
                sp(running=False, stage='error', message='Scan timed out (8 min limit).')
                self._json({'leads': [{'error': 'Timed out. Try a shorter date range.'}], 'debug': {}})
            else:
                self._json(result_box[0] or {'leads': [], 'debug': {}})

        else:
            self._json({'error': 'Not found'}, 404)

    def log_message(self, fmt, *args):
        print(f'  [{args[1]}] {args[0]}')

# ─── Auto-launch server.py ────────────────────────────────────────────────────

def is_port_open(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex(('localhost', port)) == 0

def start_proxy_server():
    if is_port_open(PROXY_PORT):
        print(f'  CORS proxy already running on port {PROXY_PORT}.')
        return
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'server.py')
    if not os.path.exists(script):
        print('  WARNING: server.py not found — CORS proxy not started.')
        return
    python  = sys.executable
    pythonw = python.replace('python.exe', 'pythonw.exe')
    exe     = pythonw if os.path.exists(pythonw) else python
    kwargs  = {}
    if sys.platform == 'win32':
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    subprocess.Popen([exe, script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
    for _ in range(6):
        time.sleep(0.5)
        if is_port_open(PROXY_PORT):
            print(f'  CORS proxy started on port {PROXY_PORT}.')
            return
    print(f'  WARNING: CORS proxy did not respond on port {PROXY_PORT}.')

# ─── Entry point ─────────────────────────────────────────────────────────────

if __name__ == '__main__':
    print('Odoo Email Link - Lead Capture Server')
    start_proxy_server()
    server = ThreadingHTTPServer(('localhost', PORT), IMAPHandler)
    print(f'Ready on http://localhost:{PORT}  |  Press Ctrl+C to stop.\n')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
