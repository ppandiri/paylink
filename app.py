import os, sqlite3, secrets, hmac
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from flask import Flask, request, render_template_string, redirect, url_for, session, abort
from functools import wraps
from integrations import Helcim, QuickBooks

app = Flask(__name__)
if (os.getenv('RENDER') or os.getenv('VERCEL')) and not all(os.getenv(k) for k in ('SECRET_KEY','ADMIN_PASSWORD','DATABASE_URL')):
    raise RuntimeError('Set SECRET_KEY, ADMIN_PASSWORD and DATABASE_URL in the hosting environment.')
app.secret_key = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=bool((os.getenv('RENDER') or os.getenv('VERCEL'))))
DB = os.environ.get('DATABASE', 'paylink.db')
PASSWORD = os.environ.get('ADMIN_PASSWORD', 'demo-password')

class Database:
    def __init__(self, connection, postgres):
        self.connection = connection
        self.postgres = postgres
    def execute(self, sql, params=()):
        return self.connection.execute(sql.replace('?', '%s') if self.postgres else sql, params)

@contextmanager
def db():
    url = os.getenv('DATABASE_URL')
    if url:
        import psycopg
        from psycopg.rows import dict_row
        c = psycopg.connect(url, row_factory=dict_row, connect_timeout=10)
    else:
        c = sqlite3.connect(DB, timeout=10)
        c.row_factory = sqlite3.Row
    try:
        with c:
            yield Database(c, bool(url))
    finally:
        c.close()

def init():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS links (id TEXT PRIMARY KEY, description TEXT NOT NULL, cents INTEGER NOT NULL CHECK(cents>0), status TEXT NOT NULL DEFAULT 'open', transaction_id TEXT UNIQUE, created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")

@app.before_request
def ensure_schema():
    init()

def csrf():
    if 'csrf' not in session: session['csrf'] = secrets.token_urlsafe(24)
    return session['csrf']
app.jinja_env.globals['csrf'] = csrf
app.jinja_env.filters['money'] = lambda c: f'${c/100:,.2f}'

def protected(f):
    @wraps(f)
    def inner(*a, **kw):
        if not session.get('admin'): return redirect(url_for('login'))
        return f(*a, **kw)
    return inner

@app.before_request
def check_csrf():
    if request.method == 'POST' and not hmac.compare_digest(request.form.get('csrf',''), csrf()): abort(400)

STYLE = '''<meta name="viewport" content="width=device-width,initial-scale=1"><style>*{box-sizing:border-box}body{margin:0;background:#f4f6fa;color:#182539;font:16px system-ui}main{max-width:1000px;margin:45px auto;padding:20px}header{display:flex;justify-content:space-between;align-items:center;margin-bottom:32px}h1{font-size:36px;letter-spacing:-1.5px;margin:10px 0}h2{font-size:20px}small,.muted{color:#64748b}section{background:white;border:1px solid #e1e7ef;border-radius:16px;padding:24px;margin:18px 0}.stats{display:flex;gap:14px;flex-wrap:wrap}.stats section{flex:1;min-width:160px}.number{font-size:30px;font-weight:700}input,button{font:inherit;padding:12px;border-radius:8px;border:1px solid #cbd5e1}input{width:100%;margin:8px 0 16px}button{background:#174bde;color:white;border:0;cursor:pointer;font-weight:600}a{color:#174bde}table{width:100%;border-collapse:collapse;text-align:left}td,th{padding:14px 8px;border-bottom:1px solid #e2e8f0} .tag{display:inline-block;padding:4px 10px;border-radius:20px;background:#e8eefc;color:#174bde;font-size:13px}.paid{background:#dcfce7;color:#166534}.checkout{max-width:510px;margin:70px auto}.scroll{overflow-x:auto}.notice{background:#fff4d7;padding:12px;border-radius:8px;font-size:14px}form.inline{display:inline}</style>'''

def page(body, **kw): return render_template_string(STYLE+'<main>'+body+'</main>', **kw)

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method=='POST' and hmac.compare_digest(request.form.get('password',''), PASSWORD):
        session.clear(); session['admin']=True; return redirect(url_for('dashboard'))
    return page('''<div class="checkout"><h1>Paylink</h1><section><h2>Merchant sign in</h2><form method="post"><input type="hidden" name="csrf" value="{{csrf()}}"><label>Password</label><input type="password" name="password" required><button>Sign in</button></form>{% if failed %}<p>Incorrect password.</p>{% endif %}</section><small>Simulation only</small></div>''', failed=request.method=='POST')

@app.post('/logout')
@protected
def logout():
    session.clear(); return redirect(url_for('login'))

@app.get('/')
@protected
def dashboard():
    with db() as c: rows=c.execute('SELECT * FROM links ORDER BY created DESC').fetchall()
    return page('''<header><b>PAYLINK / Merchant workspace</b><form method="post" action="/logout"><input type="hidden" name="csrf" value="{{csrf()}}"><button>Sign out</button></form></header><span class="tag">DEMO MODE</span><h1>Payments, simplified.</h1><p class="muted">Create payment links and track collections.</p><div class="stats"><section><small>Collected (simulated)</small><div class="number">{{paid|money}}</div></section><section><small>Outstanding</small><div class="number">{{open_amount|money}}</div></section><section><small>Payment links</small><div class="number">{{rows|length}}</div></section></div><section><h2>Create payment link</h2><form method="post" action="/links"><input type="hidden" name="csrf" value="{{csrf()}}"><label>Description</label><input name="description" maxlength="160" required placeholder="Invoice #1042"><label>Amount (USD)</label><input name="amount" type="number" min="0.01" max="100000" step="0.01" required placeholder="250.00"><button>Create link</button></form></section><section><h2>Payment links</h2><div class="scroll"><table><tr><th>Description</th><th>Amount</th><th>Status</th><th>Checkout</th></tr>{% for r in rows %}<tr><td>{{r.description}}</td><td>{{r.cents|money}}</td><td><span class="tag {{r.status}}">{{r.status}}</span></td><td><a href="{{url_for('checkout',key=r.id)}}">Open</a> <button type="button" onclick="navigator.clipboard.writeText(this.previousElementSibling.href).then(()=>this.textContent='Copied').catch(()=>alert('Copy the Open link manually'))">Copy</button></td></tr>{% else %}<tr><td colspan="4">No links yet.</td></tr>{% endfor %}</table></div></section><section><h2>Integrations</h2><p>Helcim: {{'token configured; adapter only' if helcim else 'not connected'}}</p><p>QuickBooks: {{'token configured; adapter only' if qbo else 'not connected'}}</p><p class="notice">Real payments and accounting writes are disabled in this demo.</p></section>''', rows=rows, paid=sum(r['cents'] for r in rows if r['status']=='paid'), open_amount=sum(r['cents'] for r in rows if r['status']=='open'),helcim=bool(os.getenv('HELCIM_API_TOKEN')),qbo=bool(os.getenv('QBO_ACCESS_TOKEN')))

@app.post('/links')
@protected
def create():
    try:
        amount=Decimal(request.form['amount']); cents=amount*100
        if not amount.is_finite() or not 1<=cents<=10000000 or cents!=cents.to_integral_value(): abort(400)
    except (InvalidOperation, KeyError, ValueError): abort(400)
    description=request.form.get('description','').strip()
    if not 1<=len(description)<=160: abort(400)
    with db() as c: c.execute('INSERT INTO links(id,description,cents) VALUES(?,?,?)',(secrets.token_urlsafe(24),description,int(cents)))
    return redirect(url_for('dashboard'))

@app.get('/p/<key>')
def checkout(key):
    with db() as c: r=c.execute('SELECT * FROM links WHERE id=?',(key,)).fetchone()
    if not r: abort(404)
    return page('''<div class="checkout"><b>PAYLINK / Checkout</b><section><span class="tag">SIMULATION ONLY</span><h2>{{r.description}}</h2><h1>{{r.cents|money}}</h1>{% if r.status=='paid' %}<p class="paid tag">Payment simulated successfully</p><p>Reference: {{r.transaction_id}}</p>{% else %}<p class="notice">No real money will move. Do not enter payment information.</p><form method="post"><input type="hidden" name="csrf" value="{{csrf()}}"><button>Simulate payment</button></form>{% endif %}</section><small>USD · Single-use link</small></div>''',r=r)

@app.post('/p/<key>')
def pay(key):
    with db() as c:
        r=c.execute('SELECT id FROM links WHERE id=?',(key,)).fetchone()
        if not r: abort(404)
        c.execute('UPDATE links SET status=\'paid\',transaction_id=? WHERE id=? AND status=\'open\'',('demo_'+secrets.token_hex(12),key))
    return redirect(url_for('checkout',key=key))

if __name__=='__main__':
    init(); app.run(host='127.0.0.1',port=8000)
