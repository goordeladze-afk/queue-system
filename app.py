from __future__ import annotations

from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, redirect, render_template, request, session, url_for, abort
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / 'queue.db'

app = Flask(__name__)
app.config['SECRET_KEY'] = 'change-this-secret-key'
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{DB_PATH}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)


class Branch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    code = db.Column(db.String(50), unique=True, nullable=False)
    prefix = db.Column(db.String(10), default='A', nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='operator')  # admin, branch_admin, operator, display
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=True)
    operator_label = db.Column(db.String(30), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    branch = db.relationship('Branch', backref='users')

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


class Ticket(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False)
    number = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='waiting')  # waiting, called, done, skipped
    issued_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    called_at = db.Column(db.DateTime, nullable=True)
    called_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    package_weight = db.Column(db.String(40), nullable=True)
    package_size = db.Column(db.String(40), nullable=True)
    package_quantity = db.Column(db.String(40), nullable=True)

    branch = db.relationship('Branch', backref='tickets')
    called_by = db.relationship('User', backref='called_tickets')

    __table_args__ = (
        db.UniqueConstraint('branch_id', 'number', name='uq_branch_ticket_number'),
    )


class QueueEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False)
    ticket_id = db.Column(db.Integer, db.ForeignKey('ticket.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    event_type = db.Column(db.String(20), nullable=False)  # issued, called, completed, skipped
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    branch = db.relationship('Branch', backref='events')
    ticket = db.relationship('Ticket', backref='events')
    user = db.relationship('User', backref='queue_events')


def login_required(role: Optional[str] = None):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user_id = session.get('user_id')
            if not user_id:
                return redirect(url_for('login', next=request.path))
            user = db.session.get(User, user_id)
            if not user or not user.is_active:
                session.clear()
                return redirect(url_for('login'))
            if role and user.role not in {role, 'admin'}:
                abort(403)
            request.current_user = user
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def current_user() -> Optional[User]:
    user_id = session.get('user_id')
    return db.session.get(User, user_id) if user_id else None


def next_ticket_number(branch_id: int) -> int:
    last = (
        db.session.query(db.func.max(Ticket.number))
        .filter(Ticket.branch_id == branch_id)
        .scalar()
    )
    return (last or 0) + 1


def get_branch_or_404(branch_id: int) -> Branch:
    branch = db.session.get(Branch, branch_id)
    if not branch or not branch.is_active:
        abort(404)
    return branch


def calculate_avg_service_seconds(branch_id: int) -> Optional[float]:
    called_events = (
        QueueEvent.query.filter_by(branch_id=branch_id, event_type='called')
        .order_by(QueueEvent.created_at.asc())
        .all()
    )
    if len(called_events) < 2:
        return None

    intervals = []
    for i in range(len(called_events) - 1):
        dt = (called_events[i + 1].created_at - called_events[i].created_at).total_seconds()
        if 0 < dt < 4 * 3600:
            intervals.append(dt)
    if not intervals:
        return None
    return sum(intervals) / len(intervals)


def build_branch_status(branch_id: int) -> dict:
    branch = get_branch_or_404(branch_id)
    last_called_ticket = (
        Ticket.query.filter_by(branch_id=branch.id)
        .filter(Ticket.called_at.isnot(None))
        .order_by(Ticket.called_at.desc())
        .first()
    )
    waiting_count = Ticket.query.filter_by(branch_id=branch.id, status='waiting').count()
    served_total = Ticket.query.filter(Ticket.branch_id == branch.id, Ticket.status.in_(['called', 'done'])).count()

    operators = {}
    for user in User.query.filter_by(branch_id=branch.id, role='operator', is_active=True).all():
        last_for_op = (
            Ticket.query.filter_by(branch_id=branch.id, called_by_user_id=user.id)
            .filter(Ticket.called_at.isnot(None))
            .order_by(Ticket.called_at.desc())
            .first()
        )
        operators[str(user.id)] = {
            'name': user.full_name,
            'label': user.operator_label or user.full_name,
            'last_number': last_for_op.number if last_for_op else None,
            'served': Ticket.query.filter_by(branch_id=branch.id, called_by_user_id=user.id).count(),
        }

    history = (
        QueueEvent.query.filter_by(branch_id=branch.id, event_type='called')
        .order_by(QueueEvent.created_at.desc())
        .limit(10)
        .all()
    )

    return {
        'branch': {'id': branch.id, 'name': branch.name, 'code': branch.code, 'prefix': branch.prefix},
        'last_called': last_called_ticket.number if last_called_ticket else None,
        'last_called_operator': last_called_ticket.called_by.operator_label if last_called_ticket and last_called_ticket.called_by else None,
        'waiting': waiting_count,
        'served_total': served_total,
        'avg_service_sec': calculate_avg_service_seconds(branch.id),
        'operators': operators,
        'history': [
            {
                'number': ev.ticket.number,
                'operator': ev.user.operator_label if ev.user else None,
                'at': ev.created_at.isoformat(),
            }
            for ev in history
        ],
    }


@app.context_processor
def inject_globals():
    return {'me': current_user()}


@app.route('/')
def index():
    branches = Branch.query.filter_by(is_active=True).order_by(Branch.name.asc()).all()
    return render_template('index.html', branches=branches)


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user = User.query.filter_by(username=username).first()
        if not user or not user.check_password(password):
            error = 'მომხმარებელი ან პაროლი არასწორია.'
        elif not user.is_active:
            error = 'ანგარიში გამორთულია.'
        else:
            session['user_id'] = user.id
            if user.role == 'admin':
                return redirect(url_for('admin_dashboard'))
            if user.role == 'branch_admin':
                return redirect(url_for('branch_dashboard'))
            if user.role == 'operator':
                return redirect(url_for('operator_panel'))
            return redirect(url_for('index'))
    return render_template('login.html', error=error)


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))


@app.route('/admin')
@login_required(role='admin')
def admin_dashboard():
    branches = Branch.query.order_by(Branch.name.asc()).all()
    users = User.query.order_by(User.role.asc(), User.full_name.asc()).all()
    return render_template('admin.html', branches=branches, users=users)


@app.route('/branch')
@login_required(role='branch_admin')
def branch_dashboard():
    user = request.current_user
    status = build_branch_status(user.branch_id)
    operators = User.query.filter_by(branch_id=user.branch_id, role='operator', is_active=True).all()
    return render_template('branch.html', status=status, operators=operators)


@app.route('/operator')
@login_required(role='operator')
def operator_panel():
    user = request.current_user
    status = build_branch_status(user.branch_id)
    mine = status['operators'].get(str(user.id), {})
    return render_template('operator.html', status=status, mine=mine)


@app.route('/display/<int:branch_id>')
def display_view(branch_id: int):
    branch = get_branch_or_404(branch_id)
    return render_template('display.html', branch=branch)


@app.route('/ticket/<int:branch_id>')
def ticket_view(branch_id: int):
    branch = get_branch_or_404(branch_id)
    return render_template('ticket.html', branch=branch)


@app.post('/api/admin/branches')
@login_required(role='admin')
def create_branch():
    name = request.form.get('name', '').strip()
    code = request.form.get('code', '').strip().lower()
    prefix = request.form.get('prefix', 'A').strip().upper() or 'A'
    if not name or not code:
        return redirect(url_for('admin_dashboard'))
    if Branch.query.filter_by(code=code).first():
        return redirect(url_for('admin_dashboard'))
    db.session.add(Branch(name=name, code=code, prefix=prefix))
    db.session.commit()
    return redirect(url_for('admin_dashboard'))


@app.post('/api/admin/users')
@login_required(role='admin')
def create_user():
    full_name = request.form.get('full_name', '').strip()
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '').strip()
    role = request.form.get('role', 'operator').strip()
    branch_id = request.form.get('branch_id') or None
    operator_label = request.form.get('operator_label', '').strip() or None

    if not (full_name and username and password and role):
        return redirect(url_for('admin_dashboard'))
    if User.query.filter_by(username=username).first():
        return redirect(url_for('admin_dashboard'))

    branch_fk = int(branch_id) if branch_id else None
    user = User(full_name=full_name, username=username, role=role, branch_id=branch_fk, operator_label=operator_label)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return redirect(url_for('admin_dashboard'))


@app.post('/api/issue/<int:branch_id>')
def issue_ticket(branch_id: int):
    branch = get_branch_or_404(branch_id)
    data = request.get_json(silent=True) or {}
    ticket = Ticket(
        branch_id=branch.id,
        number=next_ticket_number(branch.id),
        status='waiting',
        package_weight=data.get('weight'),
        package_size=data.get('size'),
        package_quantity=data.get('quantity'),
    )
    db.session.add(ticket)
    db.session.flush()
    db.session.add(QueueEvent(branch_id=branch.id, ticket_id=ticket.id, event_type='issued'))
    db.session.commit()
    return jsonify({'number': ticket.number, 'prefix': branch.prefix})


@app.post('/api/call-next')
@login_required(role='operator')
def call_next():
    user = request.current_user
    ticket = (
        Ticket.query.filter_by(branch_id=user.branch_id, status='waiting')
        .order_by(Ticket.number.asc())
        .first()
    )
    if not ticket:
        return jsonify({'message': 'no_more_tickets'})

    ticket.status = 'called'
    ticket.called_at = datetime.utcnow()
    ticket.called_by_user_id = user.id
    db.session.add(QueueEvent(branch_id=user.branch_id, ticket_id=ticket.id, user_id=user.id, event_type='called'))
    db.session.commit()
    return jsonify({'number': ticket.number, 'prefix': user.branch.prefix, 'operator': user.operator_label or user.full_name})


@app.post('/api/call-exact')
@login_required(role='operator')
def call_exact():
    user = request.current_user
    payload = request.get_json(silent=True) or {}
    number = int(payload.get('number', 0))
    ticket = Ticket.query.filter_by(branch_id=user.branch_id, number=number).first()
    if not ticket:
        return jsonify({'error': 'not_found', 'message': 'ეს ნომერი ვერ მოიძებნა.'}), 404

    ticket.status = 'called'
    ticket.called_at = datetime.utcnow()
    ticket.called_by_user_id = user.id
    db.session.add(QueueEvent(branch_id=user.branch_id, ticket_id=ticket.id, user_id=user.id, event_type='called'))
    db.session.commit()
    return jsonify({'number': ticket.number, 'prefix': user.branch.prefix, 'operator': user.operator_label or user.full_name})


@app.get('/api/status/<int:branch_id>')
def branch_status(branch_id: int):
    return jsonify(build_branch_status(branch_id))


@app.cli.command('seed')
def seed_command():
    seed_data()
    print('Seed data created.')


def seed_data() -> None:
    db.create_all()
    if Branch.query.count() > 0:
        return

    tbilisi = Branch(name='თბილისი', code='tbilisi', prefix='A')
    ბათუმი = Branch(name='ბათუმი', code='batumi', prefix='B')
    db.session.add_all([tbilisi, ბათუმი])
    db.session.flush()

    admin = User(full_name='სისტემის ადმინი', username='admin', role='admin')
    admin.set_password('admin123')

    branch_admin = User(full_name='თბილისის მენეჯერი', username='tbilisi_admin', role='branch_admin', branch_id=tbilisi.id)
    branch_admin.set_password('branch123')

    op1 = User(full_name='ნინო გიორგაძე', username='nino', role='operator', branch_id=tbilisi.id, operator_label='ოპერატორი 1')
    op1.set_password('1234')
    op2 = User(full_name='ლუკა ბერიძე', username='luka', role='operator', branch_id=tbilisi.id, operator_label='ოპერატორი 2')
    op2.set_password('1234')
    op3 = User(full_name='ბათუმის ოპერატორი', username='batumi_op', role='operator', branch_id=ბათუმი.id, operator_label='ოპერატორი 1')
    op3.set_password('1234')

    db.session.add_all([admin, branch_admin, op1, op2, op3])
    db.session.commit()


with app.app_context():
    db.create_all()
    seed_data()


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=8000)
