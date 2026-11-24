"""Opaque server-side sessions: disable/expiry changes take effect on every check."""
import hashlib
import re
import secrets
import threading
import time
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from argon2.low_level import Type

from .store import Store, audit, application_for_flavor


PASSWORDS = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1, type=Type.ID)
PASSWORD_SLOTS = threading.BoundedSemaphore(4)


class AuthError(Exception):
    def __init__(self, status, code, message, retry_after=None, *, diagnostic_reason='', session_owner=None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retry_after = retry_after
        self.diagnostic_reason = diagnostic_reason
        self.session_owner = session_owner


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


APPLICATIONS = ('studio', 'batch')


def request_application(request):
    flavor = request.headers.get('x-studio-flavor', '')
    app = application_for_flavor(flavor)
    if request.headers.get('x-respect-application', app) != app:
        raise AuthError(403, 'application_mismatch', '客户端应用标识不匹配')
    return app


def applications_for(db, uid):
    row = db.execute('SELECT scope FROM user_application_access WHERE user_id=?', (uid,)).fetchone()
    return list(APPLICATIONS) if not row or row['scope']=='both' else [row['scope']]


def set_applications(db, uid, apps):
    if not apps or len(set(apps)) != len(apps) or not set(apps).issubset(APPLICATIONS):
        raise ValueError('请选择一个或两个有效应用')
    scope = 'both' if len(apps)==2 else apps[0]
    db.execute('INSERT INTO user_application_access VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET scope=excluded.scope',
               (uid, scope))


def require_application(db, uid, application, session_id=None):
    if application not in applications_for(db, uid):
        raise AuthError(403, 'application_not_granted', '此账号未开通当前应用，请联系管理员', session_owner=uid)
    if session_id:
        row = db.execute('SELECT application FROM session_applications WHERE session_id=?', (session_id,)).fetchone()
        if not row:
            # An existing pre-upgrade session adopts its first verified application.
            db.execute('INSERT OR IGNORE INTO session_applications SELECT id,? FROM sessions WHERE id=? '
                       'AND revoked_at IS NULL', (application, session_id))
            row = db.execute('SELECT application FROM session_applications WHERE session_id=?', (session_id,)).fetchone()
        if not row:
            raise AuthError(401, 'invalid_session', '登录状态无效，请重新登录')
        if row['application'] != application:
            raise AuthError(403, 'application_mismatch', '登录会话属于另一个应用，请在当前应用重新登录', session_owner=uid)


def username(value):
    value = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.@+\-]{2,63}", value):
        raise ValueError("账号须为 3–64 位英文字母、数字或 _ . @ + -")
    return value


def validate_password(value):
    if not 12 <= len(value) <= 128:
        raise ValueError("密码长度须为 12–128 个字符")


class AuthService:
    def __init__(self, settings, clock=time.time):
        self.settings, self.clock = settings, clock
        self.store = Store(settings.database)
        self.store.initialize()
        self.dummy_hash = PASSWORDS.hash(secrets.token_urlsafe(32))

    def now(self):
        return int(self.clock())

    def rate(self, buckets):
        """Count attempts before password hashing. Persist across restarts/workers."""
        now, wait = self.now(), 0
        with self.store.connect(write=True) as db:
            db.execute("DELETE FROM rate_limits WHERE started_at<=?", (now-self.settings.rate_window,))
            for key, limit in buckets:
                row = db.execute("SELECT * FROM rate_limits WHERE bucket=?", (key,)).fetchone()
                if row and row["attempts"] >= limit:
                    wait = max(wait, row["started_at"] + self.settings.rate_window - now)
            if not wait:
                for key, _ in buckets:
                    db.execute("INSERT INTO rate_limits VALUES(?,?,1) ON CONFLICT(bucket) "
                               "DO UPDATE SET attempts=attempts+1", (key, now))
        if wait:
            raise AuthError(429, "rate_limited", "请求过于频繁，请稍后重试", wait)

    def _account(self, user):
        if not user or not user["enabled"]:
            raise AuthError(403, "account_disabled", "账号已停用，请联系管理员")
        if user["expires_at"] is not None and user["expires_at"] <= self.now():
            raise AuthError(403, "account_expired", "账号使用期限已到，请联系管理员")

    @staticmethod
    def public_user(user):
        return {k: user[k] for k in ("id", "username", "expires_at", "max_devices")}

    def _tokens(self):
        return secrets.token_urlsafe(32), secrets.token_urlsafe(48)

    def _result(self, user, session, access, refresh):
        return {"token_type": "Bearer", "access_token": access, "refresh_token": refresh,
                "access_expires_at": session["access_expires_at"],
                "refresh_expires_at": session["expires_at"], "session_id": session["id"],
                "server_time": self.now(), "check_after_seconds": 60,
                "user": self.public_user(user)}

    def authenticate_password(self, name, password, ip):
        name = username(name)
        self.rate([("login:ip:"+digest(ip), self.settings.login_ip_limit),
                   ("login:user:"+digest(name), self.settings.login_user_limit)])
        with self.store.connect() as db:
            user = db.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
        if not PASSWORD_SLOTS.acquire(blocking=False):
            raise AuthError(503, "auth_busy", "登录服务繁忙，请稍后重试", 3)
        try:
            encoded = user["password_hash"] if user else self.dummy_hash
            try:
                matched = PASSWORDS.verify(encoded, password)
            except (VerificationError, InvalidHashError):
                matched = False
            new_hash = PASSWORDS.hash(password) if matched and PASSWORDS.check_needs_rehash(encoded) else None
        finally:
            PASSWORD_SLOTS.release()
        if not matched or not user:
            raise AuthError(401, "invalid_credentials", "账号或密码不正确")
        return user, new_hash

    def checked_login_account(self, db, user, new_hash):
        current = db.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        if not current or current["password_hash"] != user["password_hash"]:
            raise AuthError(401, "invalid_credentials", "账号信息已更新，请重新登录")
        self._account(current)
        if new_hash:
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (new_hash, user["id"]))
        return current

    def login(self, name, password, device_id, device_name, ip, application='studio'):
        user, new_hash = self.authenticate_password(name, password, ip)
        now = self.now()
        access, refresh = self._tokens()
        sid, device = str(uuid.uuid4()), digest(device_id)
        with self.store.connect(write=True) as db:
            current = self.checked_login_account(db, user, new_hash)
            require_application(db, user['id'], application)
            count = db.execute("SELECT COUNT(DISTINCT device_hash) FROM sessions "
                               "WHERE user_id=? AND revoked_at IS NULL AND expires_at>? AND device_hash<>?",
                               (user["id"], now, device)).fetchone()[0]
            if current["max_devices"] and count >= current["max_devices"]:
                raise AuthError(403, "device_limit", "已达到登录设备数量上限，请退出其他设备或联系管理员")
            self._revoke_sessions(db, now, 'same_device_login', 'user_id=? AND device_hash=? AND NOT EXISTS '
                                  '(SELECT 1 FROM session_applications a WHERE a.session_id=sessions.id AND a.application<>?)',
                                  (user['id'], device, application))
            db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                       (sid, user["id"], device, device_name, digest(access), digest(refresh),
                        now+self.settings.access_seconds, now+self.settings.session_seconds, now, now))
            db.execute('INSERT INTO session_applications VALUES(?,?)', (sid, application))
            audit(db, now, "login", user["id"], sid)
            session = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        return self._result(current, session, access, refresh)

    @staticmethod
    def _require_session(db, session, device_id, now):
        if not session:
            reason = 'session_not_found'
        elif session['device_hash'] != digest(device_id):
            reason = 'device_mismatch'
        elif session['revoked_at'] is not None:
            row = db.execute('SELECT reason FROM session_revocations WHERE session_id=?', (session['id'],)).fetchone()
            reason = row['reason'] if row else 'session_revoked'
        elif session['expires_at'] <= now:
            reason = 'session_expired'
        else:
            return
        raise AuthError(401, 'invalid_session', '登录状态无效，请重新登录', diagnostic_reason=reason,
                        session_owner=session['user_id'] if session else None)

    def verify(self, token, device_id, application='studio'):
        now = self.now()
        with self.store.connect() as db:
            session = db.execute("SELECT * FROM sessions WHERE access_hash=?", (digest(token),)).fetchone()
            self._require_session(db, session, device_id, now)
            require_application(db, session['user_id'], application, session['id'])
            if session["access_expires_at"] <= now:
                raise AuthError(401, "access_expired", "登录凭证需续期", session_owner=session['user_id'])
            user = db.execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()
            self._account(user)
        return {"valid": True, "user": self.public_user(user), "session_id": session["id"],
                "access_expires_at": session["access_expires_at"], "server_time": now,
                "check_after_seconds": 60}

    def refresh(self, token, device_id, ip, application='studio'):
        self.rate([("refresh:ip:"+digest(ip), 120)])
        now, replayed = self.now(), False
        access, refresh = self._tokens()
        with self.store.connect(write=True) as db:
            session = db.execute("SELECT * FROM sessions WHERE refresh_hash=?", (digest(token),)).fetchone()
            if not session:
                used = db.execute("SELECT s.* FROM used_refresh r JOIN sessions s ON s.id=r.session_id "
                                  "WHERE r.token_hash=?", (digest(token),)).fetchone()
                if used and used["device_hash"] == digest(device_id):
                    require_application(db, used['user_id'], application, used['id'])
                    self._revoke_sessions(db, now, 'refresh_reused', 'id=?', (used['id'],))
                    audit(db, now, "refresh_replay_revoked", used["user_id"], used["id"])
                    replayed = True
                else:
                    raise AuthError(401, "invalid_session", "登录状态无效，请重新登录",
                                    diagnostic_reason='device_mismatch' if used else 'session_not_found')
            else:
                self._require_session(db, session, device_id, now)
                require_application(db, session['user_id'], application, session['id'])
                user = db.execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()
                self._account(user)
                db.execute("INSERT INTO used_refresh VALUES(?,?)", (digest(token), session["id"]))
                db.execute("UPDATE sessions SET access_hash=?,refresh_hash=?,access_expires_at=?,last_seen_at=? "
                           "WHERE id=?", (digest(access), digest(refresh),
                                         min(now+self.settings.access_seconds, session["expires_at"]), now, session["id"]))
                session = db.execute("SELECT * FROM sessions WHERE id=?", (session["id"],)).fetchone()
        if replayed:
            # Raise only after COMMIT so replay revocation is not rolled back.
            raise AuthError(401, "refresh_reused", "续期凭证已使用，该登录已撤销，请重新登录",
                            session_owner=used['user_id'])
        return self._result(user, session, access, refresh)

    def logout(self, token, device_id, application='studio'):
        now = self.now()
        with self.store.connect(write=True) as db:
            session = db.execute("SELECT * FROM sessions WHERE refresh_hash=?", (digest(token),)).fetchone()
            if not session:
                session = db.execute("SELECT s.* FROM used_refresh r JOIN sessions s ON s.id=r.session_id "
                                     "WHERE r.token_hash=?", (digest(token),)).fetchone()
            if session and session["device_hash"] == digest(device_id) and session["revoked_at"] is None:
                require_application(db, session['user_id'], application, session['id'])
                self._revoke_sessions(db, now, 'manual_logout', 'id=?', (session['id'],))
                audit(db, now, "logout", session["user_id"], session["id"])
        return {"ok": True}

    def create_user(self, name, password, expires_at=None, max_devices=0, applications=APPLICATIONS):
        name = username(name)
        validate_password(password)
        if max_devices < 0:
            raise ValueError("设备上限不能为负数，0 表示不限")
        encoded = PASSWORDS.hash(password)
        uid = str(uuid.uuid4())
        with self.store.connect(write=True) as db:
            db.execute("INSERT INTO users VALUES(?,?,?,1,?,?,?)",
                       (uid, name, encoded, expires_at, max_devices, self.now()))
            set_applications(db, uid, applications)
            audit(db, self.now(), "admin_create", uid)
        return uid

    def manage_user(self, name, *, enabled=None, expires_at="unchanged", max_devices=None,
                    password=None, revoke=False, applications=None):
        if password is not None:
            validate_password(password)
        if max_devices is not None and max_devices < 0:
            raise ValueError("设备上限不能为负数")
        encoded = PASSWORDS.hash(password) if password is not None else None
        with self.store.connect(write=True) as db:
            user = db.execute("SELECT * FROM users WHERE username=?", (username(name),)).fetchone()
            if not user:
                raise ValueError("账号不存在")
            updates = {}
            if applications is not None:
                previous = applications_for(db, user['id'])
                set_applications(db, user['id'], applications)
                if set(previous) - set(applications):
                    self._revoke_sessions(db, self.now(), 'application_removed', 'user_id=? AND NOT EXISTS '
                                          '(SELECT 1 FROM session_applications a WHERE a.session_id=sessions.id AND a.application=?)',
                                          (user['id'], applications[0]))
            if enabled is not None:
                updates["enabled"] = int(enabled)
            if expires_at != "unchanged":
                updates["expires_at"] = expires_at
            if max_devices is not None:
                updates["max_devices"] = max_devices
            if encoded:
                updates["password_hash"] = encoded
            for key, value in updates.items():  # Column names are constants above, never user input.
                db.execute(f"UPDATE users SET {key}=? WHERE id=?", (value, user["id"]))
            if revoke or encoded or enabled is False or max_devices is not None:
                cause = ('account_disabled' if enabled is False else 'password_reset' if encoded else
                         'device_limit_updated' if max_devices is not None else 'admin_revoked')
                self.revoke_account_sessions(db, user["id"], cause)
            audit(db, self.now(), "admin_update", user["id"])

    @staticmethod
    def _revoke_sessions(db, now, reason, predicate, args):
        # Predicates are fixed column comparisons; values are bound parameters.
        where = 'revoked_at IS NULL AND ' + predicate
        db.execute('INSERT INTO session_revocations(session_id,reason) SELECT id,? FROM sessions WHERE ' + where,
                   (reason, *args))
        db.execute('UPDATE sessions SET revoked_at=? WHERE ' + where, (now, *args))

    def revoke_account_sessions(self, db, uid, reason='admin_revoked'):
        self._revoke_sessions(db, self.now(), reason, 'user_id=?', (uid,))
        db.execute("DELETE FROM team_sessions WHERE user_id=?", (uid,))

    def prune(self):
        now = self.now()
        with self.store.connect(write=True) as db:
            db.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
            db.execute("DELETE FROM rate_limits WHERE started_at<=?", (now-self.settings.rate_window,))
            from .task_archive import eligible
            db.execute(f"DELETE FROM audit WHERE {eligible('audit')} AND at<?", (now-90*86400,))
            db.execute('DELETE FROM admin_sessions WHERE expires_at<=?', (now,))
            db.execute('DELETE FROM team_sessions WHERE expires_at<=?', (now,))
            db.execute(f"DELETE FROM admin_audit WHERE {eligible('admin_audit')} AND at<?", (now-90*86400,))
            from .diagnostics import prune
            prune(db, now)
            from .provider_monitor import prune as prune_monitors
            prune_monitors(db, now)
            from .client_reports import prune as prune_reports
            prune_reports(db, now)
            from .relay_api import prune as prune_relay
            prune_relay(self, db)
