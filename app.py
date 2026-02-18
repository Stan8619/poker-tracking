import os
import sqlite3
from datetime import datetime, date
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, g, jsonify
)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'poker-tracking-secret-change-me-in-prod')
DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'poker.db')

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db

@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()

def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            net_result REAL NOT NULL,
            currency TEXT NOT NULL DEFAULT 'EUR',
            session_date DATE NOT NULL,
            poker_type TEXT NOT NULL,
            location TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS exchange_rates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_currency TEXT NOT NULL,
            to_currency TEXT NOT NULL,
            rate REAL NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(from_currency, to_currency)
        );
    ''')
    defaults = [
        ('USD', 'EUR', 0.92), ('EUR', 'USD', 1.09),
        ('GBP', 'EUR', 1.17), ('EUR', 'GBP', 0.85),
        ('GBP', 'USD', 1.27), ('USD', 'GBP', 0.79),
    ]
    for fc, tc, rate in defaults:
        db.execute(
            'INSERT OR IGNORE INTO exchange_rates (from_currency, to_currency, rate) VALUES (?,?,?)',
            (fc, tc, rate)
        )
    db.commit()
    db.close()

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in first.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def convert(amount, from_cur, to_cur, db):
    if from_cur == to_cur:
        return amount
    row = db.execute(
        'SELECT rate FROM exchange_rates WHERE from_currency=? AND to_currency=?',
        (from_cur, to_cur)
    ).fetchone()
    if row:
        return round(amount * row['rate'], 2)
    return amount

@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form['username'].strip()
        email = request.form['email'].strip().lower()
        password = request.form['password']
        confirm = request.form['confirm_password']
        if not username or not email or not password:
            flash('All fields are required.', 'error')
            return render_template('register.html')
        if password != confirm:
            flash('Passwords do not match.', 'error')
            return render_template('register.html')
        if len(password) < 6:
            flash('Password must be at least 6 characters.', 'error')
            return render_template('register.html')
        db = get_db()
        try:
            db.execute(
                'INSERT INTO users (username, email, password_hash) VALUES (?,?,?)',
                (username, email, generate_password_hash(password))
            )
            db.commit()
            flash('Account created! Please log in.', 'success')
            return redirect(url_for('login'))
        except sqlite3.IntegrityError:
            flash('Username or email already exists.', 'error')
    return render_template('register.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        identifier = request.form['identifier'].strip()
        password = request.form['password']
        db = get_db()
        user = db.execute(
            'SELECT * FROM users WHERE username=? OR email=?',
            (identifier, identifier.lower())
        ).fetchone()
        if user and check_password_hash(user['password_hash'], password):
            session['user_id'] = user['id']
            session['username'] = user['username']
            return redirect(url_for('dashboard'))
        flash('Invalid credentials.', 'error')
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    flash('Logged out.', 'info')
    return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    db = get_db()
    display_currency = request.args.get('currency', 'EUR')
    year_filter = request.args.get('year', '')
    month_filter = request.args.get('month', '')
    years = db.execute(
        "SELECT DISTINCT strftime('%Y', session_date) as y FROM sessions WHERE user_id=? ORDER BY y DESC",
        (session['user_id'],)
    ).fetchall()
    query = 'SELECT * FROM sessions WHERE user_id=?'
    params = [session['user_id']]
    if year_filter:
        query += " AND strftime('%Y', session_date)=?"
        params.append(year_filter)
    if month_filter:
        query += " AND strftime('%m', session_date)=?"
        params.append(month_filter.zfill(2))
    query += ' ORDER BY session_date DESC'
    rows = db.execute(query, params).fetchall()
    sessions_data = []
    total = 0
    type_stats = {}
    cumulative = []
    running = 0
    sorted_rows = sorted(rows, key=lambda r: r['session_date'])
    for r in sorted_rows:
        converted = convert(r['net_result'], r['currency'], display_currency, db)
        running += converted
        cumulative.append({'date': r['session_date'], 'cumulative': running, 'result': converted})
        total += converted
        pt = r['poker_type']
        if pt not in type_stats:
            type_stats[pt] = {'count': 0, 'total': 0, 'wins': 0, 'losses': 0}
        type_stats[pt]['count'] += 1
        type_stats[pt]['total'] += converted
        if converted >= 0:
            type_stats[pt]['wins'] += 1
        else:
            type_stats[pt]['losses'] += 1
    for r in rows:
        converted = convert(r['net_result'], r['currency'], display_currency, db)
        sessions_data.append({
            'id': r['id'], 'net_result': r['net_result'], 'currency': r['currency'],
            'converted': converted, 'session_date': r['session_date'],
            'poker_type': r['poker_type'], 'location': r['location']
        })
    session_count = len(sessions_data)
    avg = round(total / session_count, 2) if session_count else 0
    currency_symbol = {'EUR': '€', 'USD': '$', 'GBP': '£'}.get(display_currency, display_currency)
    return render_template('dashboard.html',
        sessions=sessions_data, total=round(total, 2), avg=avg,
        session_count=session_count, type_stats=type_stats, cumulative=cumulative,
        display_currency=display_currency, currency_symbol=currency_symbol,
        years=[y['y'] for y in years], year_filter=year_filter, month_filter=month_filter)

@app.route('/add', methods=['GET', 'POST'])
@login_required
def add_session():
    if request.method == 'POST':
        try:
            net_result = float(request.form['net_result'])
            currency = request.form['currency']
            session_date = request.form['session_date']
            poker_type = request.form['poker_type']
            location = request.form.get('location', '').strip()
            if currency not in ('EUR', 'USD', 'GBP'):
                flash('Invalid currency.', 'error')
                return render_template('add_session.html')
            if poker_type not in ('Kitchen Poker', 'Cash Game', 'Tournament'):
                flash('Invalid poker type.', 'error')
                return render_template('add_session.html')
            db = get_db()
            db.execute(
                'INSERT INTO sessions (user_id, net_result, currency, session_date, poker_type, location) VALUES (?,?,?,?,?,?)',
                (session['user_id'], net_result, currency, session_date, poker_type, location)
            )
            db.commit()
            flash('Session added!', 'success')
            return redirect(url_for('dashboard'))
        except (ValueError, KeyError):
            flash('Please fill all required fields correctly.', 'error')
    return render_template('add_session.html', today=date.today().isoformat())

@app.route('/edit/<int:sid>', methods=['GET', 'POST'])
@login_required
def edit_session(sid):
    db = get_db()
    s = db.execute('SELECT * FROM sessions WHERE id=? AND user_id=?', (sid, session['user_id'])).fetchone()
    if not s:
        flash('Session not found.', 'error')
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        try:
            net_result = float(request.form['net_result'])
            currency = request.form['currency']
            session_date = request.form['session_date']
            poker_type = request.form['poker_type']
            location = request.form.get('location', '').strip()
            db.execute(
                'UPDATE sessions SET net_result=?, currency=?, session_date=?, poker_type=?, location=? WHERE id=? AND user_id=?',
                (net_result, currency, session_date, poker_type, location, sid, session['user_id'])
            )
            db.commit()
            flash('Session updated!', 'success')
            return redirect(url_for('dashboard'))
        except (ValueError, KeyError):
            flash('Invalid data.', 'error')
    return render_template('edit_session.html', s=s)

@app.route('/delete/<int:sid>', methods=['POST'])
@login_required
def delete_session(sid):
    db = get_db()
    db.execute('DELETE FROM sessions WHERE id=? AND user_id=?', (sid, session['user_id']))
    db.commit()
    flash('Session deleted.', 'info')
    return redirect(url_for('dashboard'))

@app.route('/rates', methods=['GET', 'POST'])
@login_required
def exchange_rates():
    db = get_db()
    if request.method == 'POST':
        pairs = [
            ('USD', 'EUR'), ('EUR', 'USD'), ('GBP', 'EUR'),
            ('EUR', 'GBP'), ('GBP', 'USD'), ('USD', 'GBP'),
        ]
        for fc, tc in pairs:
            key = f'rate_{fc}_{tc}'
            val = request.form.get(key)
            if val:
                try:
                    rate = float(val)
                    db.execute(
                        'INSERT OR REPLACE INTO exchange_rates (from_currency, to_currency, rate, updated_at) VALUES (?,?,?,?)',
                        (fc, tc, rate, datetime.utcnow())
                    )
                except ValueError:
                    pass
        db.commit()
        flash('Exchange rates updated!', 'success')
        return redirect(url_for('exchange_rates'))
    rates = db.execute('SELECT * FROM exchange_rates').fetchall()
    rate_map = {(r['from_currency'], r['to_currency']): r['rate'] for r in rates}
    return render_template('rates.html', rate_map=rate_map)

@app.context_processor
def inject_now():
    return {'now': datetime.utcnow}

with app.app_context():
    init_db()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
