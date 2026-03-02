import os, io, csv, sqlite3
from datetime import datetime, date
from functools import wraps
from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, g, jsonify, Response, make_response)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'poker-tracking-secret-change-me-in-prod')
DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'poker.db')
CURRENCIES = ('EUR', 'USD', 'GBP')
CURRENCY_SYMBOLS = {'EUR': '€', 'USD': '$', 'GBP': '£'}
POKER_TYPES = ('Kitchen Poker', 'Cash Game', 'Tournament')
ADMIN_USERNAME = 'Stan'

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE); g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL"); g.db.execute("PRAGMA foreign_keys=ON")
    return g.db

@app.teardown_appcontext
def close_db(exc):
    db = g.pop('db', None)
    if db: db.close()

def init_db():
    db = sqlite3.connect(DATABASE); db.execute("PRAGMA foreign_keys=ON")
    db.executescript('''
        CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, default_currency TEXT NOT NULL DEFAULT 'EUR', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, net_result REAL NOT NULL, currency TEXT NOT NULL DEFAULT 'EUR', session_date DATE NOT NULL, poker_type TEXT NOT NULL, location_city TEXT DEFAULT '', location_venue TEXT DEFAULT '', buy_in REAL, comment TEXT DEFAULT '', rate_eur_usd REAL NOT NULL DEFAULT 1.20, rate_eur_gbp REAL NOT NULL DEFAULT 0.87, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS global_rates (id INTEGER PRIMARY KEY CHECK (id = 1), eur_usd REAL NOT NULL DEFAULT 1.20, eur_gbp REAL NOT NULL DEFAULT 0.87, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS teams (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, created_by INTEGER NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (created_by) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS team_members (id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL DEFAULT 'pending', share_results INTEGER NOT NULL DEFAULT 1, joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE, FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE, UNIQUE(team_id, user_id));
        CREATE TABLE IF NOT EXISTS kitchen_poker_events (id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL, created_by INTEGER NOT NULL, event_date DATE NOT NULL, currency TEXT NOT NULL DEFAULT 'EUR', input_mode TEXT NOT NULL DEFAULT 'net', chips_per_buyin REAL, buyin_value REAL, status TEXT NOT NULL DEFAULT 'pending', validated_by INTEGER, validated_at TIMESTAMP, rate_eur_usd REAL NOT NULL DEFAULT 1.20, rate_eur_gbp REAL NOT NULL DEFAULT 0.87, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE, FOREIGN KEY (created_by) REFERENCES users(id), FOREIGN KEY (validated_by) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS kitchen_poker_results (id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL, user_id INTEGER, external_name TEXT, poker_result REAL NOT NULL DEFAULT 0, pizza_amount REAL NOT NULL DEFAULT 0, side_bet_amount REAL NOT NULL DEFAULT 0, other_amount REAL NOT NULL DEFAULT 0, comment TEXT DEFAULT '', FOREIGN KEY (event_id) REFERENCES kitchen_poker_events(id) ON DELETE CASCADE, FOREIGN KEY (user_id) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS kp_imports (id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL, user_id INTEGER NOT NULL, session_id INTEGER NOT NULL, imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (event_id) REFERENCES kitchen_poker_events(id), FOREIGN KEY (user_id) REFERENCES users(id), FOREIGN KEY (session_id) REFERENCES sessions(id), UNIQUE(event_id, user_id));
        CREATE TABLE IF NOT EXISTS ongoing_games (id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL, created_by INTEGER NOT NULL, chips_per_buyin INTEGER NOT NULL, buyin_value REAL NOT NULL, currency TEXT NOT NULL DEFAULT 'EUR', status TEXT NOT NULL DEFAULT 'active', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (team_id) REFERENCES teams(id), FOREIGN KEY (created_by) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS ongoing_game_players (id INTEGER PRIMARY KEY AUTOINCREMENT, game_id INTEGER NOT NULL, user_id INTEGER, external_name TEXT, rebuys INTEGER NOT NULL DEFAULT 0, final_chips INTEGER, FOREIGN KEY (game_id) REFERENCES ongoing_games(id) ON DELETE CASCADE, FOREIGN KEY (user_id) REFERENCES users(id));
        CREATE TABLE IF NOT EXISTS ext_merges (id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL, external_name TEXT NOT NULL, merged_to_user_id INTEGER NOT NULL, FOREIGN KEY (team_id) REFERENCES teams(id), FOREIGN KEY (merged_to_user_id) REFERENCES users(id), UNIQUE(team_id, external_name));
    ''')
    # Migration: add columns if missing
    try: db.execute("SELECT comment FROM sessions LIMIT 1")
    except: db.execute("ALTER TABLE sessions ADD COLUMN comment TEXT DEFAULT ''")
    try: db.execute("SELECT share_results FROM team_members LIMIT 1")
    except: db.execute("ALTER TABLE team_members ADD COLUMN share_results INTEGER NOT NULL DEFAULT 1")
    try: db.execute("SELECT archived FROM teams LIMIT 1")
    except: db.execute("ALTER TABLE teams ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
    try: db.execute("SELECT delete_requested_by FROM teams LIMIT 1")
    except: db.execute("ALTER TABLE teams ADD COLUMN delete_requested_by INTEGER")
    try: db.execute("SELECT home_order FROM team_members LIMIT 1")
    except: db.execute("ALTER TABLE team_members ADD COLUMN home_order INTEGER")
    db.execute('INSERT OR IGNORE INTO global_rates (id, eur_usd, eur_gbp) VALUES (1, 1.20, 0.87)')
    db.commit(); db.close()

# ── Helpers ──
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session: flash('Please log in first.', 'warning'); return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def get_current_user(db):
    if 'user_id' not in session: return None
    return db.execute('SELECT * FROM users WHERE id=?', (session['user_id'],)).fetchone()

def get_global_rates(db):
    row = db.execute('SELECT eur_usd, eur_gbp FROM global_rates WHERE id=1').fetchone()
    return (row['eur_usd'], row['eur_gbp']) if row else (1.20, 0.87)

def convert_with_rates(amount, from_cur, to_cur, eur_usd, eur_gbp):
    if from_cur == to_cur: return amount
    if from_cur == 'EUR': ea = amount
    elif from_cur == 'USD': ea = amount / eur_usd if eur_usd else amount
    elif from_cur == 'GBP': ea = amount / eur_gbp if eur_gbp else amount
    else: return amount
    if to_cur == 'EUR': return round(ea, 2)
    elif to_cur == 'USD': return round(ea * eur_usd, 2)
    elif to_cur == 'GBP': return round(ea * eur_gbp, 2)
    return round(amount, 2)

def format_result(value, symbol=''):
    if value > 0: return f"+{symbol}{value:,.2f}"
    elif value < 0: return f"-{symbol}{abs(value):,.2f}"
    return f"{symbol}0.00"

def is_team_admin(db, tid, uid):
    m = db.execute('SELECT role FROM team_members WHERE team_id=? AND user_id=?', (tid, uid)).fetchone()
    return m and m['role'] in ('creator', 'admin')

def is_team_member(db, tid, uid):
    m = db.execute('SELECT role FROM team_members WHERE team_id=? AND user_id=?', (tid, uid)).fetchone()
    return m and m['role'] in ('creator', 'admin', 'member')

def next_home_order(db, uid):
    """Return first available home_order slot (1,2,3) or None if all taken."""
    used = {r['home_order'] for r in db.execute('SELECT home_order FROM team_members WHERE user_id=? AND role IN ("creator","admin","member") AND home_order IS NOT NULL', (uid,)).fetchall()}
    for i in [1, 2, 3]:
        if i not in used: return i
    return None

def get_notifications(db, uid):
    pm = db.execute('SELECT COUNT(*) as c FROM team_members tm JOIN team_members my ON tm.team_id = my.team_id WHERE my.user_id=? AND my.role IN ("creator","admin") AND tm.role="pending"', (uid,)).fetchone()['c']
    pk = db.execute('SELECT COUNT(*) as c FROM kitchen_poker_events kpe JOIN team_members my ON kpe.team_id = my.team_id WHERE my.user_id=? AND my.role IN ("creator","admin") AND kpe.status="pending"', (uid,)).fetchone()['c']
    dr = db.execute('SELECT COUNT(*) as c FROM teams t JOIN team_members my ON t.id=my.team_id WHERE my.user_id=? AND my.role IN ("creator","admin") AND t.delete_requested_by IS NOT NULL AND t.delete_requested_by!=? AND t.archived=0', (uid, uid)).fetchone()['c']
    return pm + pk + dr

def get_team_notifications(db, tid, uid):
    if not is_team_admin(db, tid, uid): return 0
    pm = db.execute('SELECT COUNT(*) as c FROM team_members WHERE team_id=? AND role=?', (tid, 'pending')).fetchone()['c']
    pk = db.execute('SELECT COUNT(*) as c FROM kitchen_poker_events WHERE team_id=? AND status=?', (tid, 'pending')).fetchone()['c']
    t = db.execute('SELECT delete_requested_by FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    dr = 1 if t and t['delete_requested_by'] and t['delete_requested_by'] != uid else 0
    return pm + pk + dr

def get_display_rates(base, eur_usd, eur_gbp):
    r = {}
    if base == 'EUR': r['USD'] = round(eur_usd, 4); r['GBP'] = round(eur_gbp, 4)
    elif base == 'USD': r['EUR'] = round(1/eur_usd, 4) if eur_usd else 0; r['GBP'] = round(eur_gbp/eur_usd, 4) if eur_usd else 0
    elif base == 'GBP': r['EUR'] = round(1/eur_gbp, 4) if eur_gbp else 0; r['USD'] = round(eur_usd/eur_gbp, 4) if eur_gbp else 0
    return r

def rates_from_base(base, ir):
    if base == 'EUR': return ir.get('USD', 1.20), ir.get('GBP', 0.87)
    elif base == 'USD':
        re = ir.get('EUR', 1); rg = ir.get('GBP', 1)
        return round(1/re, 6) if re else 1.20, round(rg/(1/re), 6) if re else 0.87
    elif base == 'GBP':
        re = ir.get('EUR', 1); ru = ir.get('USD', 1)
        eg = round(1/re, 6) if re else 0.87; eu = round(ru*eg, 6) if re else 1.20
        return eu, eg
    return 1.20, 0.87

def resolve_player_name(r, merges_map):
    if r.get('user_id'):
        return r.get('username', f"User#{r['user_id']}"), r['user_id'], False
    ext = r.get('external_name') or ''
    if ext in merges_map: return merges_map[ext]['username'], merges_map[ext]['user_id'], False
    return f"Ext-{ext}", None, True

def collect_form_players(form):
    """Collect players from form, handling index gaps from deleted rows."""
    players = []; seen_m = set(); seen_e = set()
    all_indices = set()
    for key in form:
        if key.startswith('player_type_'):
            try: all_indices.add(int(key.split('_')[-1]))
            except: pass
    for idx in sorted(all_indices):
        pt = form.get(f'player_type_{idx}', '')
        pk = float(form.get(f'poker_{idx}', '0').strip() or '0')
        pz = float(form.get(f'pizza_{idx}', '0').strip() or '0')
        sb = float(form.get(f'sidebet_{idx}', '0').strip() or '0')
        ot = float(form.get(f'other_{idx}', '0').strip() or '0')
        cm = form.get(f'comment_{idx}', '').strip()
        uid = None; ext = None
        if pt == 'member':
            uid = int(form.get(f'member_id_{idx}', 0)) or None
            if uid:
                if uid in seen_m: return None, 'Duplicate team member.'
                seen_m.add(uid)
        elif pt == 'external_list':
            ext = form.get(f'ext_list_name_{idx}', '').strip()
            if ext:
                if ext.lower() in seen_e: return None, 'Duplicate external player.'
                seen_e.add(ext.lower())
        else:
            ext = form.get(f'external_name_{idx}', '').strip()
            if ext:
                if ext.lower() in seen_e: return None, 'Duplicate external player.'
                seen_e.add(ext.lower())
        if uid or ext: players.append((uid, ext, pk, pz, sb, ot, cm))
    return players, None

def check_zero_sum(players):
    tp = round(sum(r[2] for r in players), 2)
    tpz = round(sum(r[3] for r in players), 2)
    tsb = round(sum(r[4] for r in players), 2)
    to = round(sum(r[5] for r in players), 2)
    if abs(tp) > 0.01 or abs(tpz) > 0.01 or abs(tsb) > 0.01 or abs(to) > 0.01:
        return f'Totals must be 0. Poker={tp}, Pizza={tpz}, Side Bet={tsb}, Other={to}'
    return None

# ── Filters ──
@app.template_filter('fmt')
def fmt_filter(value, symbol=''):
    return format_result(value, symbol)

@app.template_filter('nf')
def number_format_filter(value, decimals=True):
    """Format number with thousands sep, optional decimals."""
    try: v = float(value)
    except: return str(value)
    if decimals: return f"{v:,.2f}"
    return f"{v:,.0f}"

@app.context_processor
def inject_globals():
    db = get_db(); uid = session.get('user_id')
    nc = get_notifications(db, uid) if uid else 0
    mt = []
    if uid:
        rows = db.execute('SELECT t.id, t.name FROM teams t JOIN team_members tm ON t.id=tm.team_id WHERE tm.user_id=? AND tm.role IN ("creator","admin","member") AND t.archived=0 ORDER BY t.name', (uid,)).fetchall()
        mt = [{'id': r['id'], 'name': r['name'], 'notif': get_team_notifications(db, r['id'], uid)} for r in rows]
    is_admin = session.get('username') == ADMIN_USERNAME
    return {'now': datetime.utcnow, 'current_year': str(date.today().year), 'CURRENCY_SYMBOLS': CURRENCY_SYMBOLS, 'CURRENCIES': CURRENCIES, 'notif_count': nc, 'nav_teams': mt, 'is_site_admin': is_admin}

# ── Auth ──
@app.route('/')
def index(): return redirect(url_for('home')) if 'user_id' in session else redirect(url_for('login'))

@app.route('/home')
@login_required
def home():
    db = get_db(); uid = session['user_id']
    rows = db.execute('SELECT t.id, t.name, tm.home_order FROM teams t JOIN team_members tm ON t.id=tm.team_id WHERE tm.user_id=? AND tm.role IN ("creator","admin","member") AND t.archived=0 AND tm.home_order IS NOT NULL ORDER BY tm.home_order', (uid,)).fetchall()
    teams = []
    for r in rows[:3]:
        ag = db.execute('SELECT id FROM ongoing_games WHERE team_id=? AND status=?', (r['id'], 'active')).fetchone()
        teams.append({'id': r['id'], 'name': r['name'], 'home_order': r['home_order'], 'active_game_id': ag['id'] if ag else None})
    total_teams = db.execute('SELECT COUNT(*) as c FROM team_members WHERE user_id=? AND role IN ("creator","admin","member")', (uid,)).fetchone()['c']
    has_more = total_teams > len(teams)
    is_admin = session.get('username') == ADMIN_USERNAME
    return render_template('home.html', home_teams=teams, has_more_teams=has_more, is_site_admin=is_admin)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        u = request.form['username'].strip(); e = request.form['email'].strip().lower()
        p = request.form['password']; cp = request.form['confirm_password']; dc = request.form.get('default_currency', 'EUR')
        if not u or not e or not p: flash('All fields required.', 'error'); return render_template('register.html')
        if u.lower().startswith('ext-'): flash('Username cannot start with "Ext-".', 'error'); return render_template('register.html')
        if p != cp: flash('Passwords mismatch.', 'error'); return render_template('register.html')
        if len(p) < 6: flash('Password min 6 chars.', 'error'); return render_template('register.html')
        db = get_db()
        try: db.execute('INSERT INTO users (username, email, password_hash, default_currency) VALUES (?,?,?,?)', (u, e, generate_password_hash(p), dc)); db.commit(); flash('Account created!', 'success'); return redirect(url_for('login'))
        except sqlite3.IntegrityError: flash('Username or email exists.', 'error')
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        i = request.form['identifier'].strip(); p = request.form['password']; db = get_db()
        u = db.execute('SELECT * FROM users WHERE LOWER(username)=LOWER(?) OR LOWER(email)=LOWER(?)', (i, i)).fetchone()
        if u and u['password_hash'] and check_password_hash(u['password_hash'], p): session['user_id'] = u['id']; session['username'] = u['username']; return redirect(url_for('home'))
        flash('Invalid credentials.', 'error')
    return render_template('login.html')

@app.route('/logout')
def logout(): session.clear(); flash('Logged out.', 'info'); return redirect(url_for('login'))

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    db = get_db(); u = get_current_user(db)
    if request.method == 'POST':
        action = request.form.get('action', 'settings')
        if action == 'password':
            old_pw = request.form.get('old_password', '')
            new_pw = request.form.get('new_password', '')
            confirm_pw = request.form.get('confirm_new_password', '')
            if not check_password_hash(u['password_hash'], old_pw):
                flash('Current password is incorrect.', 'error')
            elif len(new_pw) < 6:
                flash('New password must be at least 6 characters.', 'error')
            elif new_pw != confirm_pw:
                flash('New passwords do not match.', 'error')
            else:
                db.execute('UPDATE users SET password_hash=? WHERE id=?', (generate_password_hash(new_pw), session['user_id'])); db.commit()
                flash('Password changed!', 'success')
        else:
            nc = request.form.get('default_currency', 'EUR')
            if nc in CURRENCIES: db.execute('UPDATE users SET default_currency=? WHERE id=?', (nc, session['user_id'])); db.commit(); flash('Updated!', 'success')
        return redirect(url_for('profile'))
    return render_template('profile.html', user=u)

@app.route('/delete-account', methods=['POST'])
@login_required
def delete_account():
    db = get_db(); uid = session['user_id']
    pw = request.form.get('confirm_password', '')
    u = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not check_password_hash(u['password_hash'], pw):
        flash('Incorrect password.', 'error'); return redirect(url_for('profile'))
    # Delete personal sessions (kp_imports cleaned via cascade or manually)
    db.execute('DELETE FROM kp_imports WHERE user_id=?', (uid,))
    db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
    # Remove from teams (but keep kitchen_poker_results for team data)
    db.execute('DELETE FROM team_members WHERE user_id=?', (uid,))
    # Cancel any ongoing games created by this user
    db.execute("UPDATE ongoing_games SET status='cancelled' WHERE created_by=? AND status='active'", (uid,))
    db.execute('DELETE FROM ongoing_game_players WHERE user_id=?', (uid,))
    # Mark user as deleted (keep record for team display)
    db.execute('UPDATE users SET username=?, email=?, password_hash=? WHERE id=?',
        (f'[deleted-{uid}]', f'deleted-{uid}@deleted', '', uid))
    db.commit()
    session.clear()
    flash('Account deleted.', 'info'); return redirect(url_for('login'))

# ── Rates ──
@app.route('/rates', methods=['GET', 'POST'])
@login_required
def exchange_rates():
    db = get_db(); u = get_current_user(db); eu, eg = get_global_rates(db)
    base = request.args.get('base', request.form.get('base_currency', u['default_currency']))
    if request.method == 'POST':
        base = request.form.get('base_currency', 'EUR'); others = [c for c in CURRENCIES if c != base]
        try:
            ir = {c: float(request.form.get(f'rate_{c}', 0)) for c in others}
            if any(v <= 0 for v in ir.values()): raise ValueError
            eu, eg = rates_from_base(base, ir)
            db.execute('UPDATE global_rates SET eur_usd=?, eur_gbp=?, updated_at=? WHERE id=1', (round(eu, 4), round(eg, 4), datetime.utcnow())); db.commit()
            flash('Rates updated!', 'success'); return redirect(url_for('exchange_rates', base=base))
        except: flash('Invalid rates.', 'error')
    others = [c for c in CURRENCIES if c != base]
    return render_template('rates.html', base=base, others=others, display_rates=get_display_rates(base, eu, eg))

# ── Dashboard ──
@app.route('/dashboard')
@login_required
def dashboard(): return user_dashboard(session['user_id'], True)

@app.route('/user/<int:uid>/dashboard')
@login_required
def view_user_dashboard(uid):
    db = get_db(); me = session['user_id']
    if uid == me: return user_dashboard(uid, True)
    # Check if target user shares results in any common team
    shared = db.execute('''SELECT 1 FROM team_members tm1 JOIN team_members tm2 ON tm1.team_id=tm2.team_id
        WHERE tm1.user_id=? AND tm2.user_id=?
        AND tm1.role IN ("creator","admin","member") AND tm2.role IN ("creator","admin","member")
        AND tm2.share_results=1 LIMIT 1''', (me, uid)).fetchone()
    if not shared: flash('This user does not share their results.', 'error'); return redirect(url_for('dashboard'))
    return user_dashboard(uid, False)

def user_dashboard(uid, is_own):
    db = get_db(); tu = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not tu: flash('User not found.', 'error'); return redirect(url_for('dashboard'))
    dc = tu['default_currency'] or 'EUR'; disp = request.args.get('currency', dc)
    cy = str(date.today().year); yf = request.args.get('year', cy); mf = request.args.get('month', ''); tf = request.args.get('poker_type', '')
    years = [y['y'] for y in db.execute("SELECT DISTINCT strftime('%Y', session_date) as y FROM sessions WHERE user_id=? ORDER BY y DESC", (uid,)).fetchall()]
    if cy not in years: years.insert(0, cy)
    q = 'SELECT * FROM sessions WHERE user_id=?'; p = [uid]
    if yf: q += " AND strftime('%Y', session_date)=?"; p.append(yf)
    if mf: q += " AND strftime('%m', session_date)=?"; p.append(mf.zfill(2))
    if tf: q += " AND poker_type=?"; p.append(tf)
    q += ' ORDER BY session_date DESC'; rows = db.execute(q, p).fetchall()
    sd = []; total = 0; ts = {}; cum = []; run = 0
    for r in sorted(rows, key=lambda x: (x['session_date'], x['id'])):
        cv = convert_with_rates(r['net_result'], r['currency'], disp, r['rate_eur_usd'], r['rate_eur_gbp'])
        run += cv; cum.append({'date': r['session_date'], 'cumulative': round(run, 2)}); total += cv
        pt = r['poker_type']
        if pt not in ts: ts[pt] = {'count': 0, 'total': 0, 'wins': 0, 'losses': 0}
        ts[pt]['count'] += 1; ts[pt]['total'] += cv
        if cv >= 0: ts[pt]['wins'] += 1
        else: ts[pt]['losses'] += 1
    for r in rows:
        cv = convert_with_rates(r['net_result'], r['currency'], disp, r['rate_eur_usd'], r['rate_eur_gbp'])
        sd.append({'id': r['id'], 'net_result': r['net_result'], 'currency': r['currency'], 'converted': cv, 'session_date': r['session_date'], 'poker_type': r['poker_type'], 'location_city': r['location_city'], 'location_venue': r['location_venue'], 'buy_in': r['buy_in'], 'comment': r['comment'] or ''})
    for pt in ts: s = ts[pt]; s['avg'] = round(s['total']/s['count'], 2) if s['count'] else 0
    sc = len(sd); avg = round(total/sc, 2) if sc else 0; total = round(total, 2)
    return render_template('dashboard.html', sessions=sd, total=total, avg=avg, session_count=sc, type_stats=ts, cumulative=cum, display_currency=disp, currency_symbol=CURRENCY_SYMBOLS.get(disp, disp), years=years, year_filter=yf, month_filter=mf, type_filter=tf, poker_types=POKER_TYPES, is_own=is_own, target_user=tu)

@app.route('/dashboard/export-csv')
@login_required
def export_sessions_csv():
    db = get_db(); uid = session['user_id']
    disp = request.args.get('currency', 'EUR')
    rows = db.execute('SELECT * FROM sessions WHERE user_id=? ORDER BY session_date DESC', (uid,)).fetchall()
    si = io.StringIO(); w = csv.writer(si)
    w.writerow(['Date', 'Type', 'Net Result', 'Currency', f'Converted ({disp})', 'City', 'Venue', 'Buy-in', 'Comment'])
    for r in rows:
        cv = convert_with_rates(r['net_result'], r['currency'], disp, r['rate_eur_usd'], r['rate_eur_gbp'])
        w.writerow([r['session_date'], r['poker_type'], r['net_result'], r['currency'], round(cv,2), r['location_city'], r['location_venue'], r['buy_in'] or '', r['comment'] or ''])
    return Response(si.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment;filename=sessions.csv'})

# ── Session CRUD ──
@app.route('/add', methods=['GET', 'POST'])
@login_required
def add_session():
    db = get_db(); u = get_current_user(db); eu, eg = get_global_rates(db)
    if request.method == 'POST':
        try:
            nr = float(request.form['net_result']); cu = request.form['currency']; sd = request.form['session_date']; pt = request.form['poker_type']
            lc = request.form.get('location_city', '').strip(); lv = request.form.get('location_venue', '').strip()
            bi = float(request.form['buy_in']) if request.form.get('buy_in', '').strip() else None
            cm = request.form.get('comment', '').strip()
            db.execute('INSERT INTO sessions (user_id, net_result, currency, session_date, poker_type, location_city, location_venue, buy_in, comment, rate_eur_usd, rate_eur_gbp) VALUES (?,?,?,?,?,?,?,?,?,?,?)', (session['user_id'], nr, cu, sd, pt, lc, lv, bi, cm, eu, eg)); db.commit()
            flash('Session added!', 'success'); return redirect(url_for('dashboard'))
        except: flash('Fill all fields correctly.', 'error')
    return render_template('add_session.html', today=date.today().isoformat(), default_currency=u['default_currency'])

@app.route('/api/add-session', methods=['POST'])
@login_required
def api_add_session():
    """JSON API for offline sync."""
    db = get_db(); eu, eg = get_global_rates(db)
    try:
        nr = float(request.form['net_result']); cu = request.form['currency']; sd = request.form['session_date']; pt = request.form['poker_type']
        lc = request.form.get('location_city', '').strip(); lv = request.form.get('location_venue', '').strip()
        bi = float(request.form['buy_in']) if request.form.get('buy_in', '').strip() else None
        cm = request.form.get('comment', '').strip()
        db.execute('INSERT INTO sessions (user_id, net_result, currency, session_date, poker_type, location_city, location_venue, buy_in, comment, rate_eur_usd, rate_eur_gbp) VALUES (?,?,?,?,?,?,?,?,?,?,?)', (session['user_id'], nr, cu, sd, pt, lc, lv, bi, cm, eu, eg)); db.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400

@app.route('/sw.js')
def service_worker():
    return app.send_static_file('sw.js'), 200, {'Content-Type': 'application/javascript', 'Service-Worker-Allowed': '/'}

@app.route('/edit/<int:sid>', methods=['GET', 'POST'])
@login_required
def edit_session(sid):
    db = get_db(); s = db.execute('SELECT * FROM sessions WHERE id=? AND user_id=?', (sid, session['user_id'])).fetchone()
    if not s: flash('Not found.', 'error'); return redirect(url_for('dashboard'))
    if request.method == 'POST':
        try:
            nr = float(request.form['net_result']); cu = request.form['currency']; sd = request.form['session_date']; pt = request.form['poker_type']
            lc = request.form.get('location_city', '').strip(); lv = request.form.get('location_venue', '').strip()
            bi = float(request.form['buy_in']) if request.form.get('buy_in', '').strip() else None
            cm = request.form.get('comment', '').strip()
            ru = float(request.form.get('rate_eur_usd', s['rate_eur_usd'])); rg = float(request.form.get('rate_eur_gbp', s['rate_eur_gbp']))
            db.execute('UPDATE sessions SET net_result=?,currency=?,session_date=?,poker_type=?,location_city=?,location_venue=?,buy_in=?,comment=?,rate_eur_usd=?,rate_eur_gbp=? WHERE id=? AND user_id=?', (nr, cu, sd, pt, lc, lv, bi, cm, ru, rg, sid, session['user_id'])); db.commit()
            flash('Updated!', 'success'); return redirect(url_for('dashboard'))
        except: flash('Invalid data.', 'error')
    return render_template('edit_session.html', s=s)

@app.route('/delete/<int:sid>', methods=['POST'])
@login_required
def delete_session(sid):
    db = get_db()
    # Remove kp_imports reference if any (but don't touch the KP event)
    db.execute('DELETE FROM kp_imports WHERE session_id=? AND user_id=?', (sid, session['user_id']))
    db.execute('DELETE FROM sessions WHERE id=? AND user_id=?', (sid, session['user_id'])); db.commit()
    flash('Deleted.', 'info'); return redirect(url_for('dashboard'))

# ── Teams ──
@app.route('/teams')
@login_required
def teams():
    db = get_db(); uid = session['user_id']
    my = db.execute('SELECT t.*, tm.role, tm.home_order FROM teams t JOIN team_members tm ON t.id=tm.team_id WHERE tm.user_id=? AND tm.role IN ("creator","admin","member") AND t.archived=0 ORDER BY t.name', (uid,)).fetchall()
    pend = db.execute('SELECT t.*, tm.role FROM teams t JOIN team_members tm ON t.id=tm.team_id WHERE tm.user_id=? AND tm.role="pending" AND t.archived=0', (uid,)).fetchall()
    avail = db.execute('SELECT t.* FROM teams t WHERE t.archived=0 AND t.id NOT IN (SELECT team_id FROM team_members WHERE user_id=?) ORDER BY t.name', (uid,)).fetchall()
    cc = db.execute('SELECT COUNT(*) as c FROM teams WHERE created_by=? AND archived=0', (uid,)).fetchone()['c']
    enriched = [{'id': t['id'], 'name': t['name'], 'role': t['role'], 'home_order': t['home_order'], 'notif': get_team_notifications(db, t['id'], uid)} for t in my]
    # Archived teams where user is admin
    archived = db.execute('SELECT t.*, tm.role FROM teams t JOIN team_members tm ON t.id=tm.team_id WHERE tm.user_id=? AND tm.role IN ("creator","admin") AND t.archived=1 ORDER BY t.name', (uid,)).fetchall()
    return render_template('teams.html', my_teams=enriched, pending=pend, available=avail, created_count=cc, archived_teams=archived)

@app.route('/teams/<int:tid>/home-order', methods=['POST'])
@login_required
def set_home_order(tid):
    db = get_db(); uid = session['user_id']
    if not is_team_member(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    val = request.form.get('home_order', '').strip()
    ho = int(val) if val in ('1', '2', '3') else None
    if ho:
        conflict = db.execute('SELECT tm.team_id FROM team_members tm JOIN teams t ON tm.team_id=t.id WHERE tm.user_id=? AND tm.home_order=? AND tm.team_id!=? AND t.archived=0', (uid, ho, tid)).fetchone()
        if conflict: flash(f'Position {ho} already used by another team.', 'error'); return redirect(url_for('teams'))
    db.execute('UPDATE team_members SET home_order=? WHERE team_id=? AND user_id=?', (ho, tid, uid)); db.commit()
    flash('Home order updated.', 'success'); return redirect(url_for('teams'))

@app.route('/teams/create', methods=['POST'])
@login_required
def create_team():
    db = get_db(); uid = session['user_id']; name = request.form.get('team_name', '').strip()
    if not name: flash('Name required.', 'error'); return redirect(url_for('teams'))
    if db.execute('SELECT COUNT(*) as c FROM teams WHERE created_by=?', (uid,)).fetchone()['c'] >= 3: flash('Max 3 teams.', 'error'); return redirect(url_for('teams'))
    cur = db.execute('INSERT INTO teams (name, created_by) VALUES (?,?)', (name, uid))
    ho = next_home_order(db, uid)
    db.execute('INSERT INTO team_members (team_id, user_id, role, share_results, home_order) VALUES (?,?,?,?,?)', (cur.lastrowid, uid, 'creator', 1, ho)); db.commit()
    flash(f'Team "{name}" created!', 'success'); return redirect(url_for('teams'))

@app.route('/teams/<int:tid>/join', methods=['POST'])
@login_required
def join_team(tid):
    db = get_db(); uid = session['user_id']
    if db.execute('SELECT * FROM team_members WHERE team_id=? AND user_id=?', (tid, uid)).fetchone(): flash('Already requested.', 'warning'); return redirect(url_for('teams'))
    db.execute('INSERT INTO team_members (team_id, user_id, role, share_results) VALUES (?,?,?,?)', (tid, uid, 'pending', 1)); db.commit()
    flash('Join request sent!', 'success'); return redirect(url_for('teams'))

@app.route('/teams/<int:tid>/leave', methods=['POST'])
@login_required
def team_leave(tid):
    db = get_db(); uid = session['user_id']; t = db.execute('SELECT * FROM teams WHERE id=?', (tid,)).fetchone()
    if t and t['created_by'] == uid: flash('Creator cannot leave.', 'error'); return redirect(url_for('teams'))
    db.execute('DELETE FROM team_members WHERE team_id=? AND user_id=?', (tid, uid)); db.commit()
    flash('Left team.', 'info'); return redirect(url_for('teams'))

@app.route('/teams/<int:tid>/archive', methods=['POST'])
@login_required
def archive_team(tid):
    db = get_db(); uid = session['user_id']
    team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    if not team or not is_team_admin(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    admin_count = db.execute('SELECT COUNT(*) as c FROM team_members WHERE team_id=? AND role IN ("creator","admin")', (tid,)).fetchone()['c']
    if admin_count >= 2:
        # Need 2nd admin confirmation
        if team['delete_requested_by'] and team['delete_requested_by'] != uid:
            # 2nd admin confirms -> archive
            db.execute('UPDATE teams SET archived=1, delete_requested_by=NULL WHERE id=?', (tid,)); db.commit()
            flash(f'Team "{team["name"]}" archived.', 'info')
        elif team['delete_requested_by'] == uid:
            flash('Already requested. Waiting for another admin to confirm.', 'warning')
        else:
            db.execute('UPDATE teams SET delete_requested_by=? WHERE id=?', (uid, tid)); db.commit()
            flash('Deletion requested. Another admin must confirm.', 'info')
    else:
        db.execute('UPDATE teams SET archived=1 WHERE id=?', (tid,)); db.commit()
        flash(f'Team "{team["name"]}" archived.', 'info')
    return redirect(url_for('team_manage', tid=tid) if not db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone() else url_for('teams'))

@app.route('/teams/<int:tid>/cancel-archive', methods=['POST'])
@login_required
def cancel_archive_request(tid):
    db = get_db(); uid = session['user_id']
    if not is_team_admin(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    db.execute('UPDATE teams SET delete_requested_by=NULL WHERE id=?', (tid,)); db.commit()
    flash('Delete request cancelled.', 'info'); return redirect(url_for('team_manage', tid=tid))

@app.route('/teams/<int:tid>/restore', methods=['POST'])
@login_required
def restore_team(tid):
    db = get_db(); uid = session['user_id']
    team = db.execute('SELECT * FROM teams WHERE id=? AND archived=1', (tid,)).fetchone()
    if not team: flash('Not found.', 'error'); return redirect(url_for('teams'))
    if not db.execute('SELECT 1 FROM team_members WHERE team_id=? AND user_id=? AND role IN ("creator","admin")', (tid, uid)).fetchone():
        flash('Only admins can restore.', 'error'); return redirect(url_for('teams'))
    db.execute('UPDATE teams SET archived=0, delete_requested_by=NULL WHERE id=?', (tid,)); db.commit()
    flash(f'Team "{team["name"]}" restored!', 'success'); return redirect(url_for('teams'))

@app.route('/teams/<int:tid>/toggle-share', methods=['POST'])
@login_required
def toggle_share(tid):
    db = get_db(); uid = session['user_id']
    m = db.execute('SELECT share_results FROM team_members WHERE team_id=? AND user_id=?', (tid, uid)).fetchone()
    if m:
        new_val = 0 if m['share_results'] else 1
        db.execute('UPDATE team_members SET share_results=? WHERE team_id=? AND user_id=?', (new_val, tid, uid)); db.commit()
        flash(f'Share results: {"Yes" if new_val else "No"}', 'success')
    return redirect(url_for('team_dashboard', tid=tid))

# ── Team Dashboard ──
@app.route('/teams/<int:tid>')
@login_required
def team_dashboard(tid):
    db = get_db(); uid = session['user_id']; team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    if not team or not is_team_member(db, tid, uid): flash('Access denied.', 'error'); return redirect(url_for('teams'))
    u = get_current_user(db); disp = request.args.get('currency', u['default_currency'])
    cy = str(date.today().year); yf = request.args.get('year', cy); vm = request.args.get('view', 'kitchen')
    ia = is_team_admin(db, tid, uid)
    my_share = db.execute('SELECT share_results FROM team_members WHERE team_id=? AND user_id=?', (tid, uid)).fetchone()
    my_share_val = my_share['share_results'] if my_share else 1
    members = db.execute('SELECT u.id, u.username, tm.role, tm.share_results FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? AND tm.role IN ("creator","admin","member") ORDER BY u.username', (tid,)).fetchall()
    merges = db.execute('SELECT * FROM ext_merges WHERE team_id=?', (tid,)).fetchall()
    mm = {}
    for m in merges:
        uu = db.execute('SELECT username FROM users WHERE id=?', (m['merged_to_user_id'],)).fetchone()
        if uu: mm[m['external_name']] = {'user_id': m['merged_to_user_id'], 'username': uu['username']}
    yq = db.execute('SELECT DISTINCT strftime("%Y", session_date) as y FROM sessions WHERE user_id IN (SELECT user_id FROM team_members WHERE team_id=? AND role IN ("creator","admin","member")) UNION SELECT DISTINCT strftime("%Y", event_date) as y FROM kitchen_poker_events WHERE team_id=? ORDER BY y DESC', (tid, tid)).fetchall()
    yl = [y['y'] for y in yq]
    if cy not in yl: yl.insert(0, cy)
    pk = db.execute('SELECT COUNT(*) as c FROM kitchen_poker_events WHERE team_id=? AND status=?', (tid, 'pending')).fetchone()['c']
    pmb = db.execute('SELECT COUNT(*) as c FROM team_members WHERE team_id=? AND role=?', (tid, 'pending')).fetchone()['c']
    ag = db.execute('SELECT * FROM ongoing_games WHERE team_id=? AND status=?', (tid, 'active')).fetchone()
    ms = []; player_kp_details = []
    if vm == 'kitchen':
        eq = 'SELECT kpe.id, kpe.event_date, kpe.currency, kpe.rate_eur_usd, kpe.rate_eur_gbp FROM kitchen_poker_events kpe WHERE kpe.team_id=? AND kpe.status="validated"'
        ep = [tid]
        if yf: eq += " AND strftime('%Y', kpe.event_date)=?"; ep.append(yf)
        events = db.execute(eq, ep).fetchall()
        pa = {}
        for ev in events:
            results = db.execute('SELECT kpr.*, u.username FROM kitchen_poker_results kpr LEFT JOIN users u ON kpr.user_id=u.id WHERE kpr.event_id=?', (ev['id'],)).fetchall()
            for r in results:
                name, ruid, ie = resolve_player_name(dict(r), mm)
                key = f"user:{ruid}" if ruid else f"ext:{r['external_name']}"
                if key not in pa: pa[key] = {'name': name, 'is_ext': ie, 'user_id': ruid, 'poker': 0, 'pizza': 0, 'side_bet': 0, 'other': 0}
                pa[key]['poker'] += convert_with_rates(r['poker_result'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
                pa[key]['pizza'] += convert_with_rates(r['pizza_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
                pa[key]['side_bet'] += convert_with_rates(r['side_bet_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
                pa[key]['other'] += convert_with_rates(r['other_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
                player_kp_details.append({'key': key, 'name': name, 'event_id': ev['id'], 'event_date': ev['event_date'],
                    'poker': convert_with_rates(r['poker_result'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp']),
                    'pizza': convert_with_rates(r['pizza_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp']),
                    'side_bet': convert_with_rates(r['side_bet_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp']),
                    'other': convert_with_rates(r['other_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])})
        for key, p in pa.items():
            p['total'] = round(p['poker']+p['pizza']+p['side_bet']+p['other'], 2)
            for k in ('poker','pizza','side_bet','other'): p[k] = round(p[k], 2)
            if any(abs(p[k]) > 0.005 for k in ('poker','pizza','side_bet','other','total')): ms.append(p)
        ms.sort(key=lambda x: x['poker'], reverse=True)
        player_kp_details.sort(key=lambda x: x['event_date'])
    else:
        for m in members:
            if not m['share_results']: continue
            q = 'SELECT * FROM sessions WHERE user_id=?'; p = [m['id']]
            if yf: q += " AND strftime('%Y', session_date)=?"; p.append(yf)
            rows = db.execute(q, p).fetchall(); totals = {}; gt = 0
            for r in rows:
                cv = convert_with_rates(r['net_result'], r['currency'], disp, r['rate_eur_usd'], r['rate_eur_gbp'])
                pt = r['poker_type']; totals[pt] = totals.get(pt, 0) + cv; gt += cv
            if abs(gt) > 0.005 or any(abs(v) > 0.005 for v in totals.values()):
                ms.append({'name': m['username'], 'user_id': m['id'], 'is_ext': False, 'totals': {k: round(v, 2) for k, v in totals.items()}, 'grand_total': round(gt, 2)})
        ms.sort(key=lambda x: x['grand_total'], reverse=True)
    return render_template('team_dashboard.html', team=team, member_stats=ms, display_currency=disp, currency_symbol=CURRENCY_SYMBOLS.get(disp, disp), is_admin=ia, poker_types=POKER_TYPES, years=yl, year_filter=yf, view_mode=vm, pending_kp=pk, pending_members=pmb, active_game=ag, my_share=my_share_val, player_kp_details=player_kp_details)

@app.route('/teams/<int:tid>/export-csv')
@login_required
def export_team_csv(tid):
    db = get_db(); uid = session['user_id']
    if not is_team_member(db, tid, uid): return redirect(url_for('teams'))
    vm = request.args.get('view', 'kitchen'); disp = request.args.get('currency', 'EUR')
    si = io.StringIO(); w = csv.writer(si)
    if vm == 'kitchen':
        w.writerow(['Player', 'Poker', 'Pizza', 'Side Bet', 'Other', 'Total'])
        merges = db.execute('SELECT * FROM ext_merges WHERE team_id=?', (tid,)).fetchall()
        mm = {}
        for m in merges:
            uu = db.execute('SELECT username FROM users WHERE id=?', (m['merged_to_user_id'],)).fetchone()
            if uu: mm[m['external_name']] = {'user_id': m['merged_to_user_id'], 'username': uu['username']}
        events = db.execute('SELECT * FROM kitchen_poker_events WHERE team_id=? AND status="validated"', (tid,)).fetchall()
        pa = {}
        for ev in events:
            results = db.execute('SELECT kpr.*, u.username FROM kitchen_poker_results kpr LEFT JOIN users u ON kpr.user_id=u.id WHERE kpr.event_id=?', (ev['id'],)).fetchall()
            for r in results:
                name, _, _ = resolve_player_name(dict(r), mm)
                if name not in pa: pa[name] = {'poker': 0, 'pizza': 0, 'sb': 0, 'other': 0}
                pa[name]['poker'] += convert_with_rates(r['poker_result'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
                pa[name]['pizza'] += convert_with_rates(r['pizza_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
                pa[name]['sb'] += convert_with_rates(r['side_bet_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
                pa[name]['other'] += convert_with_rates(r['other_amount'], ev['currency'], disp, ev['rate_eur_usd'], ev['rate_eur_gbp'])
        for n, v in sorted(pa.items()):
            t = v['poker']+v['pizza']+v['sb']+v['other']
            w.writerow([n, round(v['poker'],2), round(v['pizza'],2), round(v['sb'],2), round(v['other'],2), round(t,2)])
    else:
        pts = set(); data = []
        members = db.execute('SELECT u.id, u.username FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? AND tm.role IN ("creator","admin","member") AND tm.share_results=1', (tid,)).fetchall()
        for m in members:
            rows = db.execute('SELECT * FROM sessions WHERE user_id=?', (m['id'],)).fetchall()
            totals = {}; gt = 0
            for r in rows:
                cv = convert_with_rates(r['net_result'], r['currency'], disp, r['rate_eur_usd'], r['rate_eur_gbp'])
                pt = r['poker_type']; totals[pt] = totals.get(pt, 0) + cv; gt += cv; pts.add(pt)
            data.append((m['username'], totals, gt))
        pts = sorted(pts); w.writerow(['Player'] + pts + ['Total'])
        for n, t, gt in data: w.writerow([n] + [round(t.get(p, 0), 2) for p in pts] + [round(gt, 2)])
    return Response(si.getvalue(), mimetype='text/csv', headers={'Content-Disposition': f'attachment;filename=team_{vm}.csv'})

@app.route('/teams/<int:tid>/export-events-csv')
@login_required
def export_team_events_csv(tid):
    db = get_db(); uid = session['user_id']
    if not is_team_member(db, tid, uid): return redirect(url_for('teams'))
    sf = request.args.get('status', ''); yf = request.args.get('year', ''); mf = request.args.get('month', '')
    q = 'SELECT kpe.*, u.username as creator_name FROM kitchen_poker_events kpe JOIN users u ON kpe.created_by=u.id WHERE kpe.team_id=?'; p = [tid]
    if sf: q += ' AND kpe.status=?'; p.append(sf)
    if yf: q += " AND strftime('%Y', kpe.event_date)=?"; p.append(yf)
    if mf: q += " AND strftime('%m', kpe.event_date)=?"; p.append(mf.zfill(2))
    q += ' ORDER BY kpe.event_date DESC'; events = db.execute(q, p).fetchall()
    merges = db.execute('SELECT * FROM ext_merges WHERE team_id=?', (tid,)).fetchall()
    mm = {}
    for m in merges:
        uu = db.execute('SELECT username FROM users WHERE id=?', (m['merged_to_user_id'],)).fetchone()
        if uu: mm[m['external_name']] = {'user_id': m['merged_to_user_id'], 'username': uu['username']}
    si = io.StringIO(); w = csv.writer(si)
    w.writerow(['Date', 'Currency', 'Status', 'Created By', 'Player', 'Poker', 'Pizza', 'Side Bet', 'Other', 'Total'])
    for ev in events:
        results = db.execute('SELECT kpr.*, u.username FROM kitchen_poker_results kpr LEFT JOIN users u ON kpr.user_id=u.id WHERE kpr.event_id=?', (ev['id'],)).fetchall()
        for r in results:
            name, _, _ = resolve_player_name(dict(r), mm)
            t = round(r['poker_result'] + r['pizza_amount'] + r['side_bet_amount'] + r['other_amount'], 2)
            w.writerow([ev['event_date'], ev['currency'], ev['status'], ev['creator_name'], name,
                round(r['poker_result'],2), round(r['pizza_amount'],2), round(r['side_bet_amount'],2), round(r['other_amount'],2), t])
    return Response(si.getvalue(), mimetype='text/csv', headers={'Content-Disposition': f'attachment;filename=team_events.csv'})

# ── Team Manage ──
@app.route('/teams/<int:tid>/manage')
@login_required
def team_manage(tid):
    db = get_db(); uid = session['user_id']; team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    if not team or not is_team_admin(db, tid, uid): flash('Access denied.', 'error'); return redirect(url_for('teams'))
    members = db.execute('SELECT u.id, u.username, u.email, tm.role, tm.joined_at FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? ORDER BY CASE tm.role WHEN "creator" THEN 0 WHEN "admin" THEN 1 WHEN "member" THEN 2 WHEN "pending" THEN 3 END, u.username', (tid,)).fetchall()
    ext_list = [e['external_name'] for e in db.execute('SELECT DISTINCT kpr.external_name FROM kitchen_poker_results kpr JOIN kitchen_poker_events kpe ON kpr.event_id=kpe.id WHERE kpe.team_id=? AND kpr.external_name IS NOT NULL AND kpr.external_name!=""', (tid,)).fetchall()]
    merges = db.execute('SELECT em.*, u.username as merged_to_name FROM ext_merges em JOIN users u ON em.merged_to_user_id=u.id WHERE em.team_id=?', (tid,)).fetchall()
    merged_names = {m['external_name'] for m in merges}
    admin_count = db.execute('SELECT COUNT(*) as c FROM team_members WHERE team_id=? AND role IN ("creator","admin")', (tid,)).fetchone()['c']
    del_requester = None
    if team['delete_requested_by']:
        del_requester = db.execute('SELECT username FROM users WHERE id=?', (team['delete_requested_by'],)).fetchone()
    return render_template('team_manage.html', team=team, members=members, current_uid=uid, unmerged_ext=[e for e in ext_list if e not in merged_names], merges=merges, active_members=[m for m in members if m['role'] in ('creator','admin','member')], admin_count=admin_count, delete_requester=del_requester)

@app.route('/teams/<int:tid>/accept/<int:uid>', methods=['POST'])
@login_required
def team_accept(tid, uid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): flash('Denied.', 'error'); return redirect(url_for('teams'))
    ho = next_home_order(db, uid)
    db.execute('UPDATE team_members SET role=?,joined_at=?,home_order=? WHERE team_id=? AND user_id=? AND role=?', ('member', datetime.utcnow(), ho, tid, uid, 'pending')); db.commit()
    flash('Accepted!', 'success'); return redirect(url_for('team_manage', tid=tid))

@app.route('/teams/<int:tid>/reject/<int:uid>', methods=['POST'])
@login_required
def team_reject(tid, uid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): flash('Denied.', 'error'); return redirect(url_for('teams'))
    db.execute('DELETE FROM team_members WHERE team_id=? AND user_id=? AND role=?', (tid, uid, 'pending')); db.commit()
    flash('Rejected.', 'info'); return redirect(url_for('team_manage', tid=tid))

@app.route('/teams/<int:tid>/promote/<int:uid>', methods=['POST'])
@login_required
def team_promote(tid, uid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): flash('Denied.', 'error'); return redirect(url_for('teams'))
    db.execute('UPDATE team_members SET role=? WHERE team_id=? AND user_id=? AND role=?', ('admin', tid, uid, 'member')); db.commit()
    flash('Promoted!', 'success'); return redirect(url_for('team_manage', tid=tid))

@app.route('/teams/<int:tid>/demote/<int:uid>', methods=['POST'])
@login_required
def team_demote(tid, uid):
    db = get_db(); t = db.execute('SELECT * FROM teams WHERE id=?', (tid,)).fetchone()
    if not t or not is_team_admin(db, tid, session['user_id']): flash('Denied.', 'error'); return redirect(url_for('teams'))
    if uid == t['created_by']: flash('Cannot demote creator.', 'error'); return redirect(url_for('team_manage', tid=tid))
    db.execute('UPDATE team_members SET role=? WHERE team_id=? AND user_id=? AND role=?', ('member', tid, uid, 'admin')); db.commit()
    flash('Demoted.', 'info'); return redirect(url_for('team_manage', tid=tid))

@app.route('/teams/<int:tid>/remove/<int:uid>', methods=['POST'])
@login_required
def team_remove(tid, uid):
    db = get_db(); t = db.execute('SELECT * FROM teams WHERE id=?', (tid,)).fetchone()
    if not t or not is_team_admin(db, tid, session['user_id']): flash('Denied.', 'error'); return redirect(url_for('teams'))
    if uid == t['created_by']: flash('Cannot remove creator.', 'error'); return redirect(url_for('team_manage', tid=tid))
    db.execute('DELETE FROM team_members WHERE team_id=? AND user_id=?', (tid, uid)); db.commit()
    flash('Removed.', 'info'); return redirect(url_for('team_manage', tid=tid))

@app.route('/teams/<int:tid>/merge-ext', methods=['POST'])
@login_required
def merge_ext(tid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): return redirect(url_for('teams'))
    en = request.form.get('external_name', '').strip(); mt = request.form.get('merge_to_user_id')
    if en and mt:
        try: db.execute('INSERT OR REPLACE INTO ext_merges (team_id, external_name, merged_to_user_id) VALUES (?,?,?)', (tid, en, int(mt))); db.commit(); flash(f'Merged!', 'success')
        except: flash('Failed.', 'error')
    return redirect(url_for('team_manage', tid=tid))

@app.route('/teams/<int:tid>/unmerge-ext', methods=['POST'])
@login_required
def unmerge_ext(tid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): return redirect(url_for('teams'))
    db.execute('DELETE FROM ext_merges WHERE team_id=? AND external_name=?', (tid, request.form.get('external_name', '').strip())); db.commit()
    flash('Unmerged.', 'info'); return redirect(url_for('team_manage', tid=tid))

# ── Kitchen Poker ──
@app.route('/teams/<int:tid>/kitchen-poker')
@login_required
def kitchen_poker_list(tid):
    db = get_db(); uid = session['user_id']; team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    if not team or not is_team_member(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    ia = is_team_admin(db, tid, uid); sf = request.args.get('status', ''); yf = request.args.get('year', str(date.today().year)); mf = request.args.get('month', '')
    q = 'SELECT kpe.*, u.username as creator_name, v.username as validator_name FROM kitchen_poker_events kpe JOIN users u ON kpe.created_by=u.id LEFT JOIN users v ON kpe.validated_by=v.id WHERE kpe.team_id=?'; p = [tid]
    if sf: q += ' AND kpe.status=?'; p.append(sf)
    if yf: q += " AND strftime('%Y', kpe.event_date)=?"; p.append(yf)
    if mf: q += " AND strftime('%m', kpe.event_date)=?"; p.append(mf.zfill(2))
    q += ' ORDER BY kpe.event_date DESC'; events = db.execute(q, p).fetchall()
    ed = []
    for e in events:
        imp = db.execute('SELECT 1 FROM kp_imports WHERE event_id=? AND user_id=?', (e['id'], uid)).fetchone()
        hr = db.execute('SELECT 1 FROM kitchen_poker_results WHERE event_id=? AND user_id=? AND poker_result!=0', (e['id'], uid)).fetchone()
        ist = ('Yes' if imp else 'No') if hr else 'n/a'
        can_import = hr and not imp and e['status'] == 'validated'
        ed.append({**dict(e), 'import_status': ist, 'can_import': can_import})
    yl = [y['y'] for y in db.execute("SELECT DISTINCT strftime('%Y', event_date) as y FROM kitchen_poker_events WHERE team_id=? ORDER BY y DESC", (tid,)).fetchall()]
    cy = str(date.today().year)
    if cy not in yl: yl.insert(0, cy)
    return render_template('kitchen_poker_list.html', team=team, events=ed, is_admin=ia, status_filter=sf, year_filter=yf, month_filter=mf, years=yl)

@app.route('/teams/<int:tid>/kitchen-poker/add', methods=['GET', 'POST'])
@login_required
def kitchen_poker_add(tid):
    db = get_db(); uid = session['user_id']; team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    if not team or not is_team_member(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    members = [{'id': m['id'], 'username': m['username']} for m in db.execute('SELECT u.id, u.username FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? AND tm.role IN ("creator","admin","member") ORDER BY u.username', (tid,)).fetchall()]
    merged = {r['external_name'] for r in db.execute('SELECT external_name FROM ext_merges WHERE team_id=?', (tid,)).fetchall()}
    ext_names = sorted(set(e['external_name'] for e in db.execute('SELECT DISTINCT kpr.external_name FROM kitchen_poker_results kpr JOIN kitchen_poker_events kpe ON kpr.event_id=kpe.id WHERE kpe.team_id=? AND kpr.external_name IS NOT NULL AND kpr.external_name!=""', (tid,)).fetchall()) - merged)
    u = get_current_user(db); eu, eg = get_global_rates(db)
    pf = request.args.get('from_game'); pfd = None
    if pf:
        game = db.execute('SELECT * FROM ongoing_games WHERE id=? AND team_id=?', (int(pf), tid)).fetchone()
        if game:
            players = db.execute('SELECT * FROM ongoing_game_players WHERE game_id=?', (game['id'],)).fetchall()
            pfd = {'currency': game['currency'], 'input_mode': 'net', 'event_date': date.today().isoformat(), 'players': []}
            for p in players:
                tb = (1+(p['rebuys'] or 0))*game['buyin_value']
                fv = (p['final_chips']/game['chips_per_buyin'])*game['buyin_value'] if p['final_chips'] is not None and game['chips_per_buyin'] > 0 else 0
                pfd['players'].append({'user_id': p['user_id'], 'external_name': p['external_name'] or '', 'poker_result': round(fv-tb, 2), 'is_member': p['user_id'] is not None})
    if request.method == 'POST':
        try:
            ed = request.form['event_date']; cu = request.form['currency']; im = request.form['input_mode']
            cpb = bv = None
            if im == 'chips':
                cpb = float(request.form.get('chips_per_buyin', 0)); bv = float(request.form.get('buyin_value', 0))
                if cpb <= 0 or bv <= 0: raise ValueError
            players, err = collect_form_players(request.form)
            if err: flash(err, 'error'); return render_template('kitchen_poker_add.html', team=team, members=members, today=date.today().isoformat(), default_currency=u['default_currency'], prefill=pfd, ext_names=ext_names)
            if im == 'chips' and cpb and bv:
                players = [(uid2, ext, round(pk*(bv/cpb), 2), pz, sb, ot, cm) for uid2, ext, pk, pz, sb, ot, cm in players]
            zerr = check_zero_sum(players)
            if zerr: flash(zerr, 'error'); return render_template('kitchen_poker_add.html', team=team, members=members, today=date.today().isoformat(), default_currency=u['default_currency'], prefill=pfd, ext_names=ext_names)
            cur = db.execute('INSERT INTO kitchen_poker_events (team_id, created_by, event_date, currency, input_mode, chips_per_buyin, buyin_value, rate_eur_usd, rate_eur_gbp) VALUES (?,?,?,?,?,?,?,?,?)', (tid, uid, ed, cu, im, cpb, bv, eu, eg))
            eid = cur.lastrowid
            for pu, ext, pk, pz, sb, ot, cm in players:
                db.execute('INSERT INTO kitchen_poker_results (event_id, user_id, external_name, poker_result, pizza_amount, side_bet_amount, other_amount, comment) VALUES (?,?,?,?,?,?,?,?)', (eid, pu, ext, pk, pz, sb, ot, cm))
            db.commit(); flash('Submitted!', 'success'); return redirect(url_for('kitchen_poker_list', tid=tid))
        except: flash('Fill correctly.', 'error')
    return render_template('kitchen_poker_add.html', team=team, members=members, today=date.today().isoformat(), default_currency=u['default_currency'], prefill=pfd, ext_names=ext_names)

@app.route('/teams/<int:tid>/kitchen-poker/<int:eid>')
@login_required
def kitchen_poker_detail(tid, eid):
    db = get_db(); uid = session['user_id']; team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    if not team or not is_team_member(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    event = db.execute('SELECT kpe.*, u.username as creator_name, v.username as validator_name FROM kitchen_poker_events kpe JOIN users u ON kpe.created_by=u.id LEFT JOIN users v ON kpe.validated_by=v.id WHERE kpe.id=? AND kpe.team_id=?', (eid, tid)).fetchone()
    if not event: flash('Not found.', 'error'); return redirect(url_for('kitchen_poker_list', tid=tid))
    results = db.execute('SELECT kpr.*, u.username FROM kitchen_poker_results kpr LEFT JOIN users u ON kpr.user_id=u.id WHERE kpr.event_id=? ORDER BY kpr.poker_result DESC', (eid,)).fetchall()
    ia = is_team_admin(db, tid, uid); hmr = any(r['user_id'] == uid for r in results)
    hpr = any(r['user_id'] == uid and r['poker_result'] != 0 for r in results)
    ai = bool(db.execute('SELECT 1 FROM kp_imports WHERE event_id=? AND user_id=?', (eid, uid)).fetchone())
    return render_template('kitchen_poker_detail.html', team=team, event=event, results=results, is_admin=ia, has_my_results=hmr, has_poker_result=hpr, already_imported=ai)

@app.route('/teams/<int:tid>/kitchen-poker/<int:eid>/validate', methods=['POST'])
@login_required
def kitchen_poker_validate(tid, eid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): return redirect(url_for('teams'))
    db.execute('UPDATE kitchen_poker_events SET status=?,validated_by=?,validated_at=? WHERE id=? AND team_id=?', ('validated', session['user_id'], datetime.utcnow(), eid, tid)); db.commit()
    flash('Validated!', 'success'); return redirect(url_for('kitchen_poker_detail', tid=tid, eid=eid))

@app.route('/teams/<int:tid>/kitchen-poker/<int:eid>/reject', methods=['POST'])
@login_required
def kitchen_poker_reject(tid, eid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): return redirect(url_for('teams'))
    db.execute('UPDATE kitchen_poker_events SET status=?,validated_by=?,validated_at=? WHERE id=? AND team_id=?', ('rejected', session['user_id'], datetime.utcnow(), eid, tid)); db.commit()
    flash('Rejected.', 'info'); return redirect(url_for('kitchen_poker_detail', tid=tid, eid=eid))

@app.route('/teams/<int:tid>/kitchen-poker/<int:eid>/delete', methods=['POST'])
@login_required
def kitchen_poker_delete(tid, eid):
    db = get_db()
    if not is_team_admin(db, tid, session['user_id']): return redirect(url_for('teams'))
    # Remove kp_imports references (imported sessions stay in users' dashboards)
    db.execute('DELETE FROM kp_imports WHERE event_id=?', (eid,))
    db.execute('DELETE FROM kitchen_poker_results WHERE event_id=?', (eid,))
    db.execute('DELETE FROM kitchen_poker_events WHERE id=? AND team_id=?', (eid, tid)); db.commit()
    flash('Deleted.', 'info'); return redirect(url_for('kitchen_poker_list', tid=tid))

@app.route('/teams/<int:tid>/kitchen-poker/<int:eid>/edit', methods=['GET', 'POST'])
@login_required
def kitchen_poker_edit(tid, eid):
    db = get_db(); uid = session['user_id']
    if not is_team_admin(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    event = db.execute('SELECT * FROM kitchen_poker_events WHERE id=? AND team_id=?', (eid, tid)).fetchone()
    if not event: flash('Not found.', 'error'); return redirect(url_for('kitchen_poker_list', tid=tid))
    members = [{'id': m['id'], 'username': m['username']} for m in db.execute('SELECT u.id, u.username FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? AND tm.role IN ("creator","admin","member") ORDER BY u.username', (tid,)).fetchall()]
    if request.method == 'POST':
        try:
            ed = request.form['event_date']; cu = request.form['currency']
            ru = float(request.form.get('rate_eur_usd', event['rate_eur_usd'])); rg = float(request.form.get('rate_eur_gbp', event['rate_eur_gbp']))
            ns = request.form.get('status', event['status'])
            players, err = collect_form_players(request.form)
            if err: flash(err, 'error'); return redirect(url_for('kitchen_poker_edit', tid=tid, eid=eid))
            zerr = check_zero_sum(players)
            if zerr: flash(zerr, 'error'); return redirect(url_for('kitchen_poker_edit', tid=tid, eid=eid))
            db.execute('UPDATE kitchen_poker_events SET event_date=?,currency=?,rate_eur_usd=?,rate_eur_gbp=?,status=? WHERE id=?', (ed, cu, ru, rg, ns, eid))
            db.execute('DELETE FROM kitchen_poker_results WHERE event_id=?', (eid,))
            for pu, ext, pk, pz, sb, ot, cm in players:
                db.execute('INSERT INTO kitchen_poker_results (event_id, user_id, external_name, poker_result, pizza_amount, side_bet_amount, other_amount, comment) VALUES (?,?,?,?,?,?,?,?)', (eid, pu, ext, pk, pz, sb, ot, cm))
            db.commit(); flash('Updated!', 'success'); return redirect(url_for('kitchen_poker_detail', tid=tid, eid=eid))
        except: flash('Invalid data.', 'error')
    results = db.execute('SELECT kpr.*, u.username FROM kitchen_poker_results kpr LEFT JOIN users u ON kpr.user_id=u.id WHERE kpr.event_id=?', (eid,)).fetchall()
    ep = [{'user_id': r['user_id'], 'external_name': r['external_name'] or '', 'poker_result': r['poker_result'], 'pizza_amount': r['pizza_amount'], 'side_bet_amount': r['side_bet_amount'], 'other_amount': r['other_amount'], 'comment': r['comment'] or '', 'is_member': r['user_id'] is not None} for r in results]
    return render_template('kitchen_poker_edit.html', team=team, event=event, members=members, existing_players=ep)

@app.route('/teams/<int:tid>/kitchen-poker/<int:eid>/import', methods=['POST'])
@login_required
def kitchen_poker_import(tid, eid):
    db = get_db(); uid = session['user_id']
    event = db.execute('SELECT * FROM kitchen_poker_events WHERE id=? AND team_id=? AND status=?', (eid, tid, 'validated')).fetchone()
    if not event: flash('Not validated.', 'error'); return redirect(url_for('kitchen_poker_list', tid=tid))
    if db.execute('SELECT 1 FROM kp_imports WHERE event_id=? AND user_id=?', (eid, uid)).fetchone(): flash('Already imported.', 'warning'); return redirect(url_for('kitchen_poker_detail', tid=tid, eid=eid))
    results = db.execute('SELECT * FROM kitchen_poker_results WHERE event_id=? AND user_id=?', (eid, uid)).fetchall()
    if not results: flash('No results for you.', 'error'); return redirect(url_for('kitchen_poker_detail', tid=tid, eid=eid))
    # ONLY poker_result for import
    total = sum(r['poker_result'] for r in results)
    if total == 0: flash('No poker result to import (poker = 0).', 'warning'); return redirect(url_for('kitchen_poker_detail', tid=tid, eid=eid))
    tn = db.execute('SELECT name FROM teams WHERE id=?', (tid,)).fetchone()['name']
    cur = db.execute('INSERT INTO sessions (user_id, net_result, currency, session_date, poker_type, location_city, location_venue, comment, rate_eur_usd, rate_eur_gbp) VALUES (?,?,?,?,?,?,?,?,?,?)', (uid, total, event['currency'], event['event_date'], 'Kitchen Poker', '', f"Team: {tn}", 'KP Import', event['rate_eur_usd'], event['rate_eur_gbp']))
    db.execute('INSERT INTO kp_imports (event_id, user_id, session_id) VALUES (?,?,?)', (eid, uid, cur.lastrowid)); db.commit()
    flash(f'Imported: {format_result(total, CURRENCY_SYMBOLS.get(event["currency"], ""))}', 'success')
    ref = request.referrer or ''
    if 'kitchen-poker/' in ref and '/kitchen-poker/' not in ref.split('?')[0].rstrip('/').rsplit('/', 1)[-1:]:
        return redirect(url_for('kitchen_poker_list', tid=tid))
    return redirect(url_for('dashboard'))

# ── Ongoing Game ──
def _save_game_players(db, gid):
    """Save rebuys/final_chips from form data for all players in a game."""
    for p in db.execute('SELECT id FROM ongoing_game_players WHERE game_id=?', (gid,)).fetchall():
        rb_key = f'rebuys_{p["id"]}'; fc_key = f'final_{p["id"]}'
        if rb_key in request.form or fc_key in request.form:
            rb = max(0, int(request.form.get(rb_key, 0) or 0))
            fs = request.form.get(fc_key, '').strip()
            fc = int(fs) if fs else None
            db.execute('UPDATE ongoing_game_players SET rebuys=?,final_chips=? WHERE id=?', (rb, fc, p['id']))
    db.commit()
@app.route('/teams/<int:tid>/game/start', methods=['GET', 'POST'])
@login_required
def start_game(tid):
    db = get_db(); uid = session['user_id']; team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    if not team or not is_team_member(db, tid, uid): flash('Denied.', 'error'); return redirect(url_for('teams'))
    active = db.execute('SELECT * FROM ongoing_games WHERE team_id=? AND status=?', (tid, 'active')).fetchone()
    if active: return redirect(url_for('manage_game', tid=tid, gid=active['id']))
    members = [{'id': m['id'], 'username': m['username']} for m in db.execute('SELECT u.id, u.username FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? AND tm.role IN ("creator","admin","member") ORDER BY u.username', (tid,)).fetchall()]
    merged = {r['external_name'] for r in db.execute('SELECT external_name FROM ext_merges WHERE team_id=?', (tid,)).fetchall()}
    ext_names = sorted(set(e['external_name'] for e in db.execute('SELECT DISTINCT kpr.external_name FROM kitchen_poker_results kpr JOIN kitchen_poker_events kpe ON kpr.event_id=kpe.id WHERE kpe.team_id=? AND kpr.external_name IS NOT NULL AND kpr.external_name!=""', (tid,)).fetchall()) - merged)
    u = get_current_user(db)
    if request.method == 'POST':
        try:
            ch = int(request.form['chips_per_buyin']); val = float(request.form['buyin_value']); cu = request.form['currency']
            if ch <= 0 or val <= 0: raise ValueError
            cur = db.execute('INSERT INTO ongoing_games (team_id, created_by, chips_per_buyin, buyin_value, currency) VALUES (?,?,?,?,?)', (tid, uid, ch, val, cu))
            gid = cur.lastrowid; sm = set(); se = set()
            all_indices = set()
            for key in request.form:
                if key.startswith('player_type_'):
                    try: all_indices.add(int(key.split('_')[-1]))
                    except: pass
            for idx in sorted(all_indices):
                pt = request.form.get(f'player_type_{idx}', '')
                if pt == 'member':
                    pu = int(request.form.get(f'member_id_{idx}', 0)) or None
                    if pu and pu not in sm: db.execute('INSERT INTO ongoing_game_players (game_id, user_id) VALUES (?,?)', (gid, pu)); sm.add(pu)
                elif pt == 'external_list':
                    ext = request.form.get(f'ext_list_name_{idx}', '').strip()
                    if ext and ext.lower() not in se: db.execute('INSERT INTO ongoing_game_players (game_id, external_name) VALUES (?,?)', (gid, ext)); se.add(ext.lower())
                else:
                    ext = request.form.get(f'external_name_{idx}', '').strip()
                    if ext and ext.lower() not in se: db.execute('INSERT INTO ongoing_game_players (game_id, external_name) VALUES (?,?)', (gid, ext)); se.add(ext.lower())
            db.commit(); return redirect(url_for('manage_game', tid=tid, gid=gid))
        except: flash('Invalid input.', 'error')
    return render_template('start_game.html', team=team, members=members, ext_names=ext_names, default_currency=u['default_currency'])

@app.route('/teams/<int:tid>/game/<int:gid>', methods=['GET', 'POST'])
@login_required
def manage_game(tid, gid):
    db = get_db(); uid = session['user_id']; team = db.execute('SELECT * FROM teams WHERE id=? AND archived=0', (tid,)).fetchone()
    game = db.execute('SELECT * FROM ongoing_games WHERE id=? AND team_id=? AND status=?', (gid, tid, 'active')).fetchone()
    if not team or not game or not is_team_member(db, tid, uid): flash('Not found.', 'error'); return redirect(url_for('team_dashboard', tid=tid))
    if request.method == 'POST':
        for p in db.execute('SELECT * FROM ongoing_game_players WHERE game_id=?', (gid,)).fetchall():
            rb = max(0, int(request.form.get(f'rebuys_{p["id"]}', 0))); fs = request.form.get(f'final_{p["id"]}', '').strip()
            fc = int(fs) if fs else None
            db.execute('UPDATE ongoing_game_players SET rebuys=?,final_chips=? WHERE id=?', (rb, fc, p['id']))
        db.commit(); flash('Saved!', 'success')
    players = db.execute('SELECT ogp.*, u.username FROM ongoing_game_players ogp LEFT JOIN users u ON ogp.user_id=u.id WHERE ogp.game_id=?', (gid,)).fetchall()
    pd = []
    for p in players:
        nm = p['username'] if p['user_id'] else f"Ext-{p['external_name']}"
        tb = (1+(p['rebuys'] or 0))*game['buyin_value']; net = None
        if p['final_chips'] is not None: net = round(((p['final_chips']/game['chips_per_buyin'])*game['buyin_value'])-tb, 2)
        pd.append({'id': p['id'], 'name': nm, 'user_id': p['user_id'], 'external_name': p['external_name'], 'rebuys': p['rebuys'] or 0, 'final_chips': p['final_chips'], 'total_buyin': tb, 'net': net})
    members = [{'id': m['id'], 'username': m['username']} for m in db.execute('SELECT u.id, u.username FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? AND tm.role IN ("creator","admin","member") ORDER BY u.username', (tid,)).fetchall()]
    emids = [p['user_id'] for p in pd if p['user_id']]; eens = [p['external_name'] for p in pd if p['external_name']]
    merged = {r['external_name'] for r in db.execute('SELECT external_name FROM ext_merges WHERE team_id=?', (tid,)).fetchall()}
    ext_names = sorted(set(e['external_name'] for e in db.execute('SELECT DISTINCT kpr.external_name FROM kitchen_poker_results kpr JOIN kitchen_poker_events kpe ON kpr.event_id=kpe.id WHERE kpe.team_id=? AND kpr.external_name IS NOT NULL AND kpr.external_name!=""', (tid,)).fetchall()) - merged - set(eens))
    return render_template('manage_game.html', team=team, game=game, players=pd, members=members, ext_names=ext_names, currency_symbol=CURRENCY_SYMBOLS.get(game['currency'], ''), existing_member_ids=emids, existing_ext_names=eens)

@app.route('/teams/<int:tid>/game/<int:gid>/add-player', methods=['POST'])
@login_required
def game_add_player(tid, gid):
    db = get_db(); game = db.execute('SELECT * FROM ongoing_games WHERE id=? AND team_id=? AND status=?', (gid, tid, 'active')).fetchone()
    if not game or not is_team_member(db, tid, session['user_id']): return redirect(url_for('team_dashboard', tid=tid))
    # Save existing player data first
    _save_game_players(db, gid)
    pt = request.form.get('add_player_type', 'member')
    if pt == 'member':
        pu = int(request.form.get('add_member_id', 0)) or None
        if pu:
            if db.execute('SELECT 1 FROM ongoing_game_players WHERE game_id=? AND user_id=?', (gid, pu)).fetchone(): flash('Already in game.', 'warning')
            else: db.execute('INSERT INTO ongoing_game_players (game_id, user_id) VALUES (?,?)', (gid, pu)); db.commit(); flash('Added!', 'success')
    else:
        ext = request.form.get('add_ext_list_name' if pt == 'external_list' else 'add_ext_name', '').strip()
        if ext:
            if db.execute('SELECT 1 FROM ongoing_game_players WHERE game_id=? AND external_name=?', (gid, ext)).fetchone(): flash('Already in game.', 'warning')
            else: db.execute('INSERT INTO ongoing_game_players (game_id, external_name) VALUES (?,?)', (gid, ext)); db.commit(); flash('Added!', 'success')
    return redirect(url_for('manage_game', tid=tid, gid=gid))

@app.route('/teams/<int:tid>/game/<int:gid>/remove-player/<int:pid>', methods=['POST'])
@login_required
def game_remove_player(tid, gid, pid):
    db = get_db()
    if not db.execute('SELECT 1 FROM ongoing_games WHERE id=? AND team_id=? AND status=?', (gid, tid, 'active')).fetchone(): return redirect(url_for('team_dashboard', tid=tid))
    # Save existing player data first
    _save_game_players(db, gid)
    db.execute('DELETE FROM ongoing_game_players WHERE id=? AND game_id=?', (pid, gid)); db.commit()
    flash('Removed.', 'info'); return redirect(url_for('manage_game', tid=tid, gid=gid))

@app.route('/teams/<int:tid>/game/<int:gid>/finalize', methods=['POST'])
@login_required
def finalize_game(tid, gid):
    db = get_db(); game = db.execute('SELECT * FROM ongoing_games WHERE id=? AND team_id=? AND status=?', (gid, tid, 'active')).fetchone()
    if not game: flash('Not found.', 'error'); return redirect(url_for('team_dashboard', tid=tid))
    players = db.execute('SELECT * FROM ongoing_game_players WHERE game_id=?', (gid,)).fetchall()
    # Save form data
    for p in players:
        rb = max(0, int(request.form.get(f'rebuys_{p["id"]}', p['rebuys'] or 0)))
        fs = request.form.get(f'final_{p["id"]}', '').strip()
        fc = int(fs) if fs else p['final_chips']
        db.execute('UPDATE ongoing_game_players SET rebuys=?,final_chips=? WHERE id=?', (rb, fc, p['id']))
    db.commit()
    # Server-side validation: all players must have final_chips, net must be 0
    players = db.execute('SELECT * FROM ongoing_game_players WHERE game_id=?', (gid,)).fetchall()
    missing = [p for p in players if p['final_chips'] is None]
    if missing:
        flash(f'All players must have final chips filled ({len(missing)} missing).', 'error')
        return redirect(url_for('manage_game', tid=tid, gid=gid))
    net_total = 0
    for p in players:
        tb = (1 + (p['rebuys'] or 0)) * game['buyin_value']
        fv = (p['final_chips'] / game['chips_per_buyin']) * game['buyin_value']
        net_total += fv - tb
    if abs(net_total) > 0.01:
        flash(f'Net total must be 0 (currently {net_total:+.2f}).', 'error')
        return redirect(url_for('manage_game', tid=tid, gid=gid))
    db.execute('UPDATE ongoing_games SET status=? WHERE id=?', ('finalized', gid)); db.commit()
    return redirect(url_for('kitchen_poker_add', tid=tid, from_game=gid))

@app.route('/teams/<int:tid>/game/<int:gid>/cancel', methods=['POST'])
@login_required
def cancel_game(tid, gid):
    db = get_db()
    db.execute('DELETE FROM ongoing_game_players WHERE game_id=?', (gid,))
    db.execute('DELETE FROM ongoing_games WHERE id=? AND team_id=?', (gid, tid))
    db.commit()
    flash('Game cancelled and data deleted.', 'info'); return redirect(url_for('team_dashboard', tid=tid))

# ── Admin: CSV Upload for KP History ──
def parse_eu_float(s):
    """Parse a float from European format: '164,25' → 164.25, handles both , and . decimals."""
    s = s.strip()
    if not s: return None
    # If contains both . and ,  →  figure out which is decimal
    if '.' in s and ',' in s:
        # 1.234,56 → European: dot=thousands, comma=decimal
        if s.rindex(',') > s.rindex('.'):
            s = s.replace('.', '').replace(',', '.')
        else:  # 1,234.56 → US format
            s = s.replace(',', '')
    elif ',' in s:
        # Could be thousands or decimal. If only one comma and <=2 digits after → decimal
        parts = s.split(',')
        if len(parts) == 2 and len(parts[1]) <= 2:
            s = s.replace(',', '.')
        else:
            s = s.replace(',', '')  # thousands separator
    return float(s)

def parse_date(s):
    """Parse DD/MM/YYYY or YYYY-MM-DD → YYYY-MM-DD."""
    s = s.strip()
    if '/' in s:
        parts = s.split('/')
        if len(parts) == 3:
            d, m, y = parts
            if len(y) == 4: return f"{y}-{m.zfill(2)}-{d.zfill(2)}"
            if len(d) == 4: return f"{d}-{m.zfill(2)}-{y.zfill(2)}"
    return s  # already YYYY-MM-DD or unknown

@app.route('/admin/kp-upload', methods=['GET', 'POST'])
@login_required
def admin_kp_upload():
    if session.get('username') != ADMIN_USERNAME: flash('Admin only.', 'error'); return redirect(url_for('dashboard'))
    db = get_db()
    user_teams = db.execute('SELECT t.id, t.name FROM teams t JOIN team_members tm ON t.id=tm.team_id WHERE tm.user_id=? AND tm.role IN ("creator","admin","member") ORDER BY t.name', (session['user_id'],)).fetchall()
    # Show existing imported event counts per team
    team_stats = []
    for t in user_teams:
        cnt = db.execute('SELECT COUNT(*) as c FROM kitchen_poker_events WHERE team_id=?', (t['id'],)).fetchone()['c']
        team_stats.append({'id': t['id'], 'name': t['name'], 'event_count': cnt})
    if request.method == 'POST':
        action = request.form.get('action', 'upload')
        tid = int(request.form['team_id'])
        if action == 'purge':
            # Delete all KP events created by admin (bulk imported) for this team
            admin_uid = session['user_id']
            events = db.execute('SELECT id FROM kitchen_poker_events WHERE team_id=? AND created_by=?', (tid, admin_uid)).fetchall()
            for ev in events:
                # Remove kp_imports references (imported sessions stay in users' dashboards)
                db.execute('DELETE FROM kp_imports WHERE event_id=?', (ev['id'],))
                db.execute('DELETE FROM kitchen_poker_results WHERE event_id=?', (ev['id'],))
                db.execute('DELETE FROM kitchen_poker_events WHERE id=?', (ev['id'],))
            db.commit()
            flash(f'{len(events)} events purged.', 'success')
            return redirect(url_for('admin_kp_upload'))

        f = request.files.get('csv_file')
        if not f or not f.filename: flash('No file.', 'error'); return redirect(url_for('admin_kp_upload'))
        eu, eg = get_global_rates(db)
        content = f.read().decode('utf-8-sig')
        # Auto-detect delimiter: semicolon or comma
        first_line = content.split('\n')[0]
        delimiter = ';' if first_line.count(';') > first_line.count(',') else ','
        reader = csv.reader(io.StringIO(content), delimiter=delimiter)
        header = [h.strip() for h in next(reader)]
        # Find column indices by flexible header matching
        header_lower = [h.lower() for h in header]
        col_map = {}
        for i, h in enumerate(header_lower):
            if h in ('date', 'dat'): col_map['date'] = i
            elif h in ('currency', 'cur'): col_map['currency'] = i
            elif h in ('type', 'category', 'cat'): col_map['category'] = i
            elif h in ('rate_eur_usd', 'eur_usd', 'rate_usd'): col_map['rate_eu'] = i
            elif h in ('rate_eur_gbp', 'eur_gbp', 'rate_gbp'): col_map['rate_eg'] = i
        # Player names = all columns after the 5 metadata columns
        meta_count = max(col_map.values()) + 1 if col_map else 5
        player_names = [header[i].strip() for i in range(meta_count, len(header)) if header[i].strip()]
        player_start = meta_count

        members_map = {}
        for m in db.execute('SELECT u.id, u.username FROM users u JOIN team_members tm ON u.id=tm.user_id WHERE tm.team_id=? AND tm.role IN ("creator","admin","member")', (tid,)).fetchall():
            members_map[m['username'].lower()] = m['id']

        events = {}; errors = []; row_num = 1
        for row in reader:
            row_num += 1
            if len(row) < meta_count + 1: continue
            try:
                edate = parse_date(row[col_map.get('date', 0)])
                cur = row[col_map.get('currency', 1)].strip().upper()
                cat_raw = row[col_map.get('category', 2)].strip().lower()
                r_eu_s = row[col_map.get('rate_eu', 3)].strip()
                r_eg_s = row[col_map.get('rate_eg', 4)].strip()
                try: r_eu = parse_eu_float(r_eu_s) or eu
                except: r_eu = eu
                try: r_eg = parse_eu_float(r_eg_s) or eg
                except: r_eg = eg
                # Normalize category
                if cat_raw in ('poker',): cat = 'poker'
                elif cat_raw in ('pizza',): cat = 'pizza'
                elif cat_raw in ('side bet', 'side_bet', 'sidebet'): cat = 'side_bet'
                elif cat_raw in ('other',): cat = 'other'
                else: errors.append(f'Row {row_num}: unknown category "{cat_raw}"'); continue

                ekey = f"{edate}_{cur}"
                if ekey not in events:
                    events[ekey] = {'date': edate, 'currency': cur, 'rate_eu': r_eu, 'rate_eg': r_eg, 'players': {}}
                amounts = row[player_start:]
                for i, pn in enumerate(player_names):
                    if i >= len(amounts): break
                    val = parse_eu_float(amounts[i])
                    if val is None or val == 0: continue
                    if pn not in events[ekey]['players']:
                        events[ekey]['players'][pn] = {'poker': 0, 'pizza': 0, 'side_bet': 0, 'other': 0}
                    events[ekey]['players'][pn][cat] += val
            except Exception as ex:
                errors.append(f'Row {row_num}: {ex}')

        count = 0
        for ek, ev in sorted(events.items()):
            if not ev['players']: continue
            cur2 = db.execute('INSERT INTO kitchen_poker_events (team_id, created_by, event_date, currency, input_mode, rate_eur_usd, rate_eur_gbp, status) VALUES (?,?,?,?,?,?,?,?)',
                (tid, session['user_id'], ev['date'], ev['currency'], 'net', ev['rate_eu'], ev['rate_eg'], 'validated'))
            eid = cur2.lastrowid
            for pn, vals in ev['players'].items():
                uid_val = members_map.get(pn.strip().lower())
                ext_name = None if uid_val else pn.strip()
                db.execute('INSERT INTO kitchen_poker_results (event_id, user_id, external_name, poker_result, pizza_amount, side_bet_amount, other_amount) VALUES (?,?,?,?,?,?,?)',
                    (eid, uid_val, ext_name, round(vals['poker'], 2), round(vals['pizza'], 2), round(vals['side_bet'], 2), round(vals['other'], 2)))
            count += 1
        db.commit()
        msg = f'{count} events imported!'
        if errors: msg += f' ({len(errors)} warnings: {"; ".join(errors[:5])})'
        flash(msg, 'success')
        return redirect(url_for('admin_kp_upload'))
    return render_template('admin_kp_upload.html', teams=user_teams, team_stats=team_stats)

@app.route('/admin/kp-template')
@login_required
def admin_kp_template():
    if session.get('username') != ADMIN_USERNAME: return redirect(url_for('dashboard'))
    si = io.StringIO(); w = csv.writer(si, delimiter=';')
    w.writerow(['Date', 'currency', 'Type', 'rate_eur_usd', 'rate_eur_gbp', 'Player1', 'Player2', 'Player3'])
    w.writerow(['15/01/2026', 'EUR', 'Poker', '1.20', '0.87', '50', '-30', '-20'])
    w.writerow(['15/01/2026', 'EUR', 'Pizza', '1.20', '0.87', '-10', '5', '5'])
    w.writerow(['15/01/2026', 'EUR', 'Side Bet', '1.20', '0.87', '100', '-100', ''])
    return Response(si.getvalue(), mimetype='text/csv', headers={'Content-Disposition': 'attachment;filename=kp_template.csv'})

# ── Init ──
with app.app_context():
    init_db()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=os.environ.get('FLASK_DEBUG', 'false').lower() == 'true')
