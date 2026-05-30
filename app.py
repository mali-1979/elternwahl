import os
import io
import uuid
import hashlib
import sqlite3
import base64
from datetime import datetime, date
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                   session, send_file, g, abort, jsonify)
import qrcode
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                Table, TableStyle, HRFlowable)
from reportlab.lib import colors

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', os.urandom(24))

DATABASE = os.path.join(os.path.dirname(__file__), 'elternwahl.db')
UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------

def get_db():
    db = getattr(g, '_db', None)
    if db is None:
        db = g._db = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA foreign_keys=ON')
    return db


@app.teardown_appcontext
def close_db(exc):
    db = getattr(g, '_db', None)
    if db:
        db.close()


def init_db():
    db = sqlite3.connect(DATABASE)
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS participants (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            child_name   TEXT NOT NULL,
            parent_name  TEXT,
            is_candidate INTEGER DEFAULT 0,
            bio          TEXT,
            voter_token  TEXT,
            created_at   TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS votes (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash   TEXT,
            candidate_id INTEGER NOT NULL,
            created_at   TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (candidate_id) REFERENCES participants(id)
        );
    ''')
    # Schema migrations for existing databases
    migrations = [
        'ALTER TABLE participants ADD COLUMN bio TEXT',
        'ALTER TABLE participants ADD COLUMN voter_token TEXT',
        'ALTER TABLE votes ADD COLUMN token_hash TEXT',
    ]
    for sql in migrations:
        try:
            db.execute(sql)
        except Exception:
            pass  # Column already exists
    # Unique index on token_hash (safe to run multiple times)
    try:
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_voter_token '
                   'ON participants(voter_token) WHERE voter_token IS NOT NULL')
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_vote_token '
                   'ON votes(token_hash) WHERE token_hash IS NOT NULL')
    except Exception:
        pass
    for k, v in [
        ('phase',          'setup'),
        ('school_name',    ''),
        ('class_name',     ''),
        ('election_title', 'Elternsprecherwahl'),
        ('admin_password', ''),
        ('wahlleitung',    ''),
        ('election_date',  ''),
        ('data_delete_days', '30'),
    ]:
        db.execute('INSERT OR IGNORE INTO settings VALUES (?,?)', (k, v))
    db.commit()
    db.close()


def get_setting(key, default=''):
    row = get_db().execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return (row['value'] or default) if row else default


def set_setting(key, value):
    db = get_db()
    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, value))
    db.commit()


def hash_pw(pw):
    return hashlib.sha256(pw.encode()).hexdigest()


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def require_admin(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get('admin'):
            return redirect(url_for('admin_login'))
        return f(*args, **kwargs)
    return wrapped


def election_info():
    return {
        'school_name':   get_setting('school_name'),
        'class_name':    get_setting('class_name'),
        'title':         get_setting('election_title'),
        'phase':         get_setting('phase'),
        'wahlleitung':   get_setting('wahlleitung'),
        'election_date': get_setting('election_date'),
    }


def phase_url(phase, external=False):
    mapping = {
        'registration': 'register',
        'voting':       'vote',
        'results':      'results',
    }
    view = mapping.get(phase, 'index')
    return url_for(view, _external=external)


# ---------------------------------------------------------------------------
# Public: Landing
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    info = election_info()
    if info['phase'] == 'setup':
        return redirect(url_for('admin_setup'))
    target = phase_url(info['phase'], external=True)
    return render_template('index.html', info=info, target_url=target)


@app.route('/qr')
def qr_image():
    info = election_info()
    target = phase_url(info['phase'], external=True)
    qr = qrcode.QRCode(box_size=10, border=4,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(target)
    qr.make(fit=True)
    img = qr.make_image(fill_color='#2C5F2E', back_color='white')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


# ---------------------------------------------------------------------------
# Public: Register
# ---------------------------------------------------------------------------

@app.route('/teilnehmen', methods=['GET', 'POST'])
def register():
    info = election_info()
    if info['phase'] not in ('registration', 'voting'):
        return redirect(url_for('index'))
    # Allow late registration even during voting phase
    allow_register = True

    error = success = None
    if request.method == 'POST':
        child_name   = request.form.get('child_name', '').strip()
        parent_name  = request.form.get('parent_name', '').strip()
        is_candidate = 1 if request.form.get('is_candidate') else 0
        bio          = request.form.get('bio', '').strip()[:300]
        consent      = request.form.get('consent')

        if not child_name:
            error = 'Bitte den Namen des Kindes eingeben.'
        elif not consent:
            error = 'Bitte der Datenschutzerklärung zustimmen, um fortzufahren.'
        else:
            db = get_db()
            existing = db.execute(
                'SELECT id FROM participants WHERE LOWER(child_name)=LOWER(?)',
                (child_name,)
            ).fetchone()
            if existing:
                error = f'„{child_name}" ist bereits registriert.'
            else:
                voter_token = str(uuid.uuid4())
                db.execute(
                    '''INSERT INTO participants
                       (child_name, parent_name, is_candidate, bio, voter_token)
                       VALUES (?,?,?,?,?)''',
                    (child_name, parent_name, is_candidate, bio, voter_token)
                )
                db.commit()
                if is_candidate:
                    success = f'Erfolgreich registriert! Du stehst zur Wahl als Kandidat/in.'
                else:
                    success = 'Erfolgreich angemeldet!'

    return render_template('register.html', info=info, error=error, success=success)


# ---------------------------------------------------------------------------
# Public: Vote
# ---------------------------------------------------------------------------

@app.route('/waehlen', methods=['GET', 'POST'])
def vote():
    info = election_info()
    if info['phase'] != 'voting':
        return redirect(url_for('index'))

    db = get_db()
    candidates = db.execute(
        '''SELECT id, child_name, parent_name, bio
           FROM participants WHERE is_candidate=1 ORDER BY child_name'''
    ).fetchall()

    error = success = None
    if request.method == 'POST':
        child_name   = request.form.get('child_name', '').strip()
        candidate_id = request.form.get('candidate_id', '').strip()
        consent      = request.form.get('consent')

        if not child_name:
            error = 'Bitte den Namen deines Kindes eingeben.'
        elif not candidate_id:
            error = 'Bitte eine Person auswählen.'
        elif not consent:
            error = 'Bitte der Datenschutzhinweisen zustimmen.'
        else:
            participant = db.execute(
                'SELECT id, voter_token FROM participants WHERE LOWER(child_name)=LOWER(?)',
                (child_name,)
            ).fetchone()
            if not participant:
                error = (f'„{child_name}" ist nicht registriert. '
                         f'Bitte zuerst auf der Anmeldeseite registrieren.')
            else:
                th = token_hash(participant['voter_token'])
                already = db.execute(
                    'SELECT id FROM votes WHERE token_hash=?', (th,)
                ).fetchone()
                if already:
                    error = f'Für „{child_name}" wurde bereits eine Stimme abgegeben.'
                else:
                    db.execute(
                        'INSERT INTO votes (token_hash, candidate_id) VALUES (?,?)',
                        (th, int(candidate_id))
                    )
                    db.commit()
                    success = 'Stimme erfolgreich abgegeben. Vielen Dank!'

    return render_template('vote.html', info=info, candidates=candidates,
                           error=error, success=success)


# ---------------------------------------------------------------------------
# Public: Results
# ---------------------------------------------------------------------------

@app.route('/ergebnis')
def results():
    info = election_info()
    db   = get_db()
    rows = db.execute('''
        SELECT p.id, p.child_name, p.parent_name, p.bio, COUNT(v.id) AS vote_count
        FROM participants p
        LEFT JOIN votes v ON v.candidate_id=p.id
        WHERE p.is_candidate=1
        GROUP BY p.id
        ORDER BY vote_count DESC, p.child_name
    ''').fetchall()
    total_votes        = db.execute('SELECT COUNT(*) AS n FROM votes').fetchone()['n']
    total_participants = db.execute('SELECT COUNT(*) AS n FROM participants').fetchone()['n']

    # Detect tie for first place
    tie = (len(rows) >= 2 and rows[0]['vote_count'] == rows[1]['vote_count']
           and rows[0]['vote_count'] > 0)

    return render_template('results.html', info=info, results=rows,
                           total_votes=total_votes, total_participants=total_participants,
                           tie=tie)


# ---------------------------------------------------------------------------
# Public: Datenschutz
# ---------------------------------------------------------------------------

@app.route('/datenschutz')
def datenschutz():
    info = election_info()
    delete_days = get_setting('data_delete_days', '30')
    return render_template('datenschutz.html', info=info, delete_days=delete_days)


# ---------------------------------------------------------------------------
# Admin: Setup
# ---------------------------------------------------------------------------

@app.route('/admin/setup', methods=['GET', 'POST'])
def admin_setup():
    if get_setting('admin_password'):
        return redirect(url_for('admin_login'))

    error = None
    if request.method == 'POST':
        school       = request.form.get('school_name', '').strip()
        klass        = request.form.get('class_name', '').strip()
        title        = request.form.get('election_title', 'Elternsprecherwahl').strip()
        wahlleitung  = request.form.get('wahlleitung', '').strip()
        edate        = request.form.get('election_date', '').strip()
        pw           = request.form.get('password', '').strip()
        pw2          = request.form.get('password2', '').strip()

        if not school or not klass:
            error = 'Bitte Schul- und Klassenname eingeben.'
        elif not pw:
            error = 'Bitte ein Admin-Passwort festlegen.'
        elif pw != pw2:
            error = 'Passwörter stimmen nicht überein.'
        else:
            db = get_db()
            for k, v in [
                ('school_name', school), ('class_name', klass),
                ('election_title', title or 'Elternsprecherwahl'),
                ('wahlleitung', wahlleitung), ('election_date', edate),
                ('admin_password', hash_pw(pw)), ('phase', 'registration'),
            ]:
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (k, v))
            db.commit()
            session['admin'] = True
            return redirect(url_for('admin_dashboard'))

    return render_template('admin/setup.html', error=error)


# ---------------------------------------------------------------------------
# Admin: Login / Logout
# ---------------------------------------------------------------------------

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if not get_setting('admin_password'):
        return redirect(url_for('admin_setup'))
    error = None
    if request.method == 'POST':
        pw = request.form.get('password', '')
        if hash_pw(pw) == get_setting('admin_password'):
            session['admin'] = True
            return redirect(url_for('admin_dashboard'))
        error = 'Falsches Passwort.'
    return render_template('admin/login.html', error=error)


@app.route('/admin/logout')
def admin_logout():
    session.pop('admin', None)
    return redirect(url_for('admin_login'))


# ---------------------------------------------------------------------------
# Admin: Dashboard
# ---------------------------------------------------------------------------

@app.route('/admin')
@require_admin
def admin_dashboard():
    db   = get_db()
    info = election_info()

    participants = db.execute(
        'SELECT * FROM participants ORDER BY created_at DESC'
    ).fetchall()

    # voted token hashes
    voted_hashes = {r['token_hash'] for r in db.execute('SELECT token_hash FROM votes').fetchall()}
    voted_ids = set()
    for p in participants:
        if p['voter_token'] and token_hash(p['voter_token']) in voted_hashes:
            voted_ids.add(p['id'])

    results_rows = db.execute('''
        SELECT p.id, p.child_name, p.parent_name, COUNT(v.id) AS vote_count
        FROM participants p
        LEFT JOIN votes v ON v.candidate_id=p.id
        WHERE p.is_candidate=1
        GROUP BY p.id
        ORDER BY vote_count DESC, p.child_name
    ''').fetchall()

    total_votes = db.execute('SELECT COUNT(*) AS n FROM votes').fetchone()['n']
    total_participants = len(participants)
    participation_pct = round(total_votes / total_participants * 100) if total_participants else 0

    return render_template('admin/dashboard.html', info=info,
                           participants=participants, results=results_rows,
                           total_votes=total_votes, total_participants=total_participants,
                           participation_pct=participation_pct, voted_ids=voted_ids)


@app.route('/admin/phase', methods=['POST'])
@require_admin
def admin_phase():
    phase = request.form.get('phase')
    if phase in ('registration', 'voting', 'results'):
        set_setting('phase', phase)
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/kandidat/<int:pid>/toggle', methods=['POST'])
@require_admin
def toggle_candidate(pid):
    db  = get_db()
    row = db.execute('SELECT is_candidate FROM participants WHERE id=?', (pid,)).fetchone()
    if row:
        db.execute('UPDATE participants SET is_candidate=? WHERE id=?',
                   (0 if row['is_candidate'] else 1, pid))
        db.commit()
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/teilnehmer/<int:pid>/loeschen', methods=['POST'])
@require_admin
def delete_participant(pid):
    db = get_db()
    p  = db.execute('SELECT voter_token FROM participants WHERE id=?', (pid,)).fetchone()
    if p and p['voter_token']:
        db.execute('DELETE FROM votes WHERE token_hash=?', (token_hash(p['voter_token']),))
    db.execute('DELETE FROM votes WHERE candidate_id=?', (pid,))
    db.execute('DELETE FROM participants WHERE id=?', (pid,))
    db.commit()
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/daten-loeschen', methods=['POST'])
@require_admin
def admin_delete_all():
    """Delete all personal data after election."""
    db = get_db()
    db.execute('DELETE FROM votes')
    db.execute('DELETE FROM participants')
    db.commit()
    return redirect(url_for('admin_dashboard'))


# ---------------------------------------------------------------------------
# Admin: PDF Export
# ---------------------------------------------------------------------------

@app.route('/admin/pdf')
@require_admin
def export_pdf():
    db   = get_db()
    info = election_info()

    rows = db.execute('''
        SELECT p.child_name, p.parent_name, COUNT(v.id) AS vote_count
        FROM participants p
        LEFT JOIN votes v ON v.candidate_id=p.id
        WHERE p.is_candidate=1
        GROUP BY p.id
        ORDER BY vote_count DESC, p.child_name
    ''').fetchall()

    total_votes        = db.execute('SELECT COUNT(*) AS n FROM votes').fetchone()['n']
    total_participants = db.execute('SELECT COUNT(*) AS n FROM participants').fetchone()['n']
    participation_pct  = round(total_votes / total_participants * 100) if total_participants else 0

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            rightMargin=2.5*cm, leftMargin=2.5*cm,
                            topMargin=2.5*cm, bottomMargin=2.5*cm)

    styles  = getSampleStyleSheet()
    GREEN   = colors.HexColor('#2C5F2E')
    LGGREEN = colors.HexColor('#E8F5E9')
    CREAM   = colors.HexColor('#FAF8F3')
    GOLD    = colors.HexColor('#C8973B')
    GREY    = colors.HexColor('#5A6B5B')

    def ps(name, **kw):
        return ParagraphStyle(name, parent=styles['Normal'], **kw)

    story = []

    # Header
    story.append(Paragraph(info['title'],
                           ps('h1', fontSize=24, fontName='Helvetica-Bold',
                              textColor=GREEN, spaceAfter=4)))
    story.append(Paragraph(
        f"{info['school_name']} &nbsp;·&nbsp; {info['class_name']}",
        ps('sub', fontSize=13, textColor=GREY, spaceAfter=2)))

    edate = info.get('election_date') or date.today().strftime('%d.%m.%Y')
    story.append(Paragraph(
        f"Wahldatum: {edate} &nbsp;·&nbsp; Protokoll erstellt: "
        f"{datetime.now().strftime('%d.%m.%Y, %H:%M Uhr')}",
        ps('date', fontSize=9, textColor=GREY, spaceAfter=12)))

    story.append(HRFlowable(width='100%', thickness=2, color=GREEN, spaceAfter=14))

    # Stats
    stats_data = [[
        Paragraph('<b>Registrierte Familien</b>', ps('s')),
        Paragraph('<b>Abgegebene Stimmen</b>', ps('s')),
        Paragraph('<b>Wahlbeteiligung</b>', ps('s')),
    ],[
        Paragraph(f'<font size="20" color="#2C5F2E"><b>{total_participants}</b></font>', ps('sv')),
        Paragraph(f'<font size="20" color="#2C5F2E"><b>{total_votes}</b></font>', ps('sv')),
        Paragraph(f'<font size="20" color="#2C5F2E"><b>{participation_pct} %</b></font>', ps('sv')),
    ]]
    st = Table(stats_data, colWidths=[5.5*cm, 5.5*cm, 5.5*cm])
    st.setStyle(TableStyle([
        ('BACKGROUND', (0,0), (-1,-1), LGGREEN),
        ('ALIGN',      (0,0), (-1,-1), 'CENTER'),
        ('VALIGN',     (0,0), (-1,-1), 'MIDDLE'),
        ('TOPPADDING', (0,0), (-1,-1), 10),
        ('BOTTOMPADDING',(0,0),(-1,-1),10),
        ('GRID',       (0,0), (-1,-1), 0.5, colors.HexColor('#B8D4B8')),
    ]))
    story.append(st)
    story.append(Spacer(1, 0.6*cm))

    # Results table
    story.append(Paragraph('Wahlergebnis', ps('sec', fontSize=14,
                           fontName='Helvetica-Bold', textColor=GREEN, spaceAfter=8)))

    data = [[
        Paragraph('<b>Pl.</b>', ps('th')),
        Paragraph('<b>Kandidat/in</b>', ps('th')),
        Paragraph('<b>Elternteil</b>', ps('th')),
        Paragraph('<b>Stimmen</b>', ps('th')),
        Paragraph('<b>Anteil</b>', ps('th')),
    ]]
    for i, r in enumerate(rows, 1):
        anteil = f"{r['vote_count']/total_votes*100:.1f} %" if total_votes else '—'
        row_bg = colors.HexColor('#FFF9E6') if i == 1 else (colors.white if i % 2 else CREAM)
        data.append([
            Paragraph(f'<b>{i}</b>' if i == 1 else str(i), ps(f'td{i}')),
            Paragraph(f'<b>{r["child_name"]}</b>' if i == 1 else r['child_name'], ps(f'td{i}b')),
            Paragraph(r['parent_name'] or '—', ps(f'td{i}c')),
            Paragraph(f'<b>{r["vote_count"]}</b>' if i == 1 else str(r['vote_count']), ps(f'td{i}d')),
            Paragraph(anteil, ps(f'td{i}e')),
        ])

    tbl = Table(data, colWidths=[1.5*cm, 5*cm, 5.5*cm, 2*cm, 2.5*cm], repeatRows=1)
    tbl.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,0), GREEN),
        ('TEXTCOLOR',     (0,0), (-1,0), colors.white),
        ('FONTNAME',      (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',      (0,0), (-1,-1), 10),
        ('ALIGN',         (0,0), (-1,-1), 'LEFT'),
        ('ALIGN',         (3,0), (-1,-1), 'CENTER'),
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
        ('TOPPADDING',    (0,0), (-1,-1), 7),
        ('BOTTOMPADDING', (0,0), (-1,-1), 7),
        ('LEFTPADDING',   (0,0), (-1,-1), 8),
        ('GRID',          (0,0), (-1,-1), 0.3, colors.HexColor('#C8DCC8')),
        ('ROWBACKGROUNDS',(0,1), (-1,-1), [colors.white, CREAM]),
        # Gold highlight for winner
        ('BACKGROUND',    (0,1), (-1,1), colors.HexColor('#FFF3CD')),
    ]))
    story.append(tbl)
    story.append(Spacer(1, 1.2*cm))

    # Signature block
    story.append(HRFlowable(width='100%', thickness=0.5, color=GREY, spaceAfter=10))
    story.append(Paragraph('Bestätigung der Wahlleiterin / des Wahlleiters',
                           ps('sig_head', fontSize=11, fontName='Helvetica-Bold',
                              textColor=GREEN, spaceAfter=8)))

    wahlleitung_name = info.get('wahlleitung') or '___________________________'
    sig_data = [[
        Paragraph(f'Datum: {edate}', ps('sig')),
        Paragraph(f'Wahlleitung: {wahlleitung_name}', ps('sig')),
    ],[
        Paragraph('____________________', ps('sig_line')),
        Paragraph('____________________', ps('sig_line')),
    ],[
        Paragraph('(Unterschrift)', ps('sig_label', fontSize=8, textColor=GREY)),
        Paragraph('(Unterschrift)', ps('sig_label', fontSize=8, textColor=GREY)),
    ]]
    sig_tbl = Table(sig_data, colWidths=[8*cm, 8*cm])
    sig_tbl.setStyle(TableStyle([
        ('ALIGN',  (0,0), (-1,-1), 'CENTER'),
        ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
        ('TOPPADDING', (0,0), (-1,-1), 6),
    ]))
    story.append(sig_tbl)
    story.append(Spacer(1, 0.5*cm))
    story.append(Paragraph(
        'Dieses Protokoll wurde automatisch durch das Elternwahl-Tool erstellt. '
        'Personenbezogene Daten werden gemäß DSGVO nach der Wahl gelöscht.',
        ps('footer', fontSize=7, textColor=GREY)))

    doc.build(story)
    buf.seek(0)
    fname = (f"Wahlprotokoll_{info['school_name']}_{info['class_name']}_"
             f"{datetime.now().strftime('%Y%m%d')}.pdf")
    return send_file(buf, mimetype='application/pdf',
                     as_attachment=True, download_name=fname)


if __name__ == '__main__':
    init_db()
    print()
    print('  ╔══════════════════════════════════════╗')
    print('  ║      Elternwahl-Tool gestartet       ║')
    print('  ╠══════════════════════════════════════╣')
    print('  ║  Startseite:  http://localhost:5000  ║')
    print('  ║  Admin:       http://localhost:5000/admin ║')
    print('  ╚══════════════════════════════════════╝')
    print()
    app.run(debug=False, host='0.0.0.0', port=5000)
