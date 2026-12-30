"""Online login and in-memory account configuration; cloud secrets are never saved locally."""
from __future__ import annotations

from http.cookies import SimpleCookie, CookieError
from http.client import HTTPException
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import paths, cloud_diagnostics
from .local_timing import stage, timed_lock
from .store import read_json, write_json


AUTH_URL = "https://login.respect.chat"
DEVICE_FILE = "studio-device.json"
COOKIE = "respect_studio_login"


class LoginRequired(Exception):
    def __init__(self, code="login_required", message="请先登录 Respect Studio", status=401):
        super().__init__(message)
        self.code, self.status = code, status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LoginManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.network_lock = threading.RLock()
        self.generation = 0
        self._verified_serial = 0
        self.tokens = None
        self.quota_protocol = False
        self.billing_protocol = False
        self.user = None
        self.local_session = ""
        self.checked_until = 0
        self.retry_at = 0
        self.last_error = None
        self.opener = urllib.request.build_opener(NoRedirect())
        self._device = None

    def device_id(self):
        if self._device:
            return self._device
        path = Path(paths.data_dir()) / DEVICE_FILE
        self._diagnostics_dir = str(path.parent)
        data = read_json(str(path), {}) or {}
        value = data.get("device_id", "") if isinstance(data, dict) else ""
        try:
            value = str(uuid.UUID(value))
        except (ValueError, TypeError, AttributeError):
            value = str(uuid.uuid4())
            write_json(str(path), {"device_id": value})
        self._device = value
        return value

    def _post(self, action, body, access=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json", "X-Respect-Quota": "1"}
        headers['X-Respect-Billing'] = '1'
        headers["X-Respect-Relay"] = "1"
        headers["X-Respect-Reference-Routing"] = "1"
        if action.startswith("relay/") or action in ("login", "verify", "refresh", "storage/sign", "adapters", "quota/reserve"):
            from . import updates
            # Re-use the verified identity for this request only, not persisted credentials.
            headers.update(updates.MANAGER.require_allowed())
        if action == 'usage':
            headers['X-Respect-Usage-Results'] = '1'
        if access:
            headers["Authorization"] = "Bearer " + access
        request = urllib.request.Request(AUTH_URL + "/api/v1/auth/" + action,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        request_id = str(uuid.uuid4())
        request.add_header('X-Studio-Request-Id', request_id)
        owner = cloud_diagnostics.identity(self)
        if not owner and self.tokens:
            owner = getattr(self, '_diagnostic_account', None)
        if action == 'login' and getattr(self, '_diagnostics_dir', ''):
            name = str(body.get('username', '')).strip().lower()
            owner = ('name:'+name, name, self._diagnostics_dir)
        started, error, status = time.monotonic(), None, 0
        try:
            timeout = 50 if action in ('relay/catalog', 'relay/reference') else 30 if action == 'client-reports' else 15
            with self.opener.open(request, timeout=timeout) as response:
                status = getattr(response, 'status', 200)
                raw = response.read(4194305)
                if len(raw) > 4194304:
                    raise ValueError("oversized auth response")
                data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("invalid auth response")
            return data
        except urllib.error.HTTPError as exc:
            error, status = exc, exc.code
            try:
                detail = json.loads(exc.read(16384)).get("error", {})
                code = str(detail.get("code", "auth_service_error"))
                message = str(detail.get("message", "登录服务返回错误"))[:300]
            except (ValueError, AttributeError):
                code, message = "auth_service_error", f"登录服务返回 HTTP {exc.code}，请稍后重试"
            if code == "https_required":
                message = "登录服务的 HTTPS 代理配置不完整，请联系管理员检查 X-Forwarded-Proto"
            raise LoginRequired(code, message, exc.code if action in ('client-reports', 'diagnostics', 'quota/reserve', 'usage') or exc.code in (401, 403, 426, 429) else 503) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, HTTPException) as exc:
            error = exc
            raise LoginRequired("auth_unavailable", "无法连接登录服务，请检查网络后重试；已有任务不会重新提交", 503) from None
        finally:
            # A frozen report cannot contain its own delivery attempts. Keep them
            # local for the next manual capture, never enqueue recursive telemetry.
            if action == 'client-reports':
                cloud_diagnostics.emit(owner, 'auth', action, started, error=error,
                    status=status, request_id=request_id, target=AUTH_URL, local_only=True)
            if action in ('login', 'verify', 'refresh', 'logout', 'storage/sign', 'adapters'):
                cloud_diagnostics.emit(owner, 'auth', action, started, error=error,
                    status=status, request_id=request_id, target=AUTH_URL)

    def matches(self, header):
        try:
            cookie = SimpleCookie()
            cookie.load(header or "")
            value = cookie[COOKIE].value if COOKIE in cookie else ""
            return bool(self.local_session) and secrets.compare_digest(value, self.local_session)
        except (ValueError, TypeError, CookieError):
            return False

    def _clear(self):
        # Invalidate local access immediately. Cleanup may wait for an in-flight
        # verification, but never holds the lock used by ordinary page requests.
        with self.lock:
            self.generation += 1
            cleared_generation = self.generation
            self.tokens = self.user = None
            self.local_session = ""
            self.checked_until = self.retry_at = 0
            self.last_error = None
        with self.network_lock:
            with self.lock:
                if self.generation != cleared_generation:
                    return
            from . import cloud_config, cloud_adapters
            cloud_adapters.clear(self)
            cloud_config.clear(self)

    def _current(self, generation):
        if self.generation != generation:
            raise LoginRequired()

    def _set_tokens(self, data):
        if (not all(isinstance(data.get(k), str) and 40 <= len(data[k]) <= 128
                    for k in ("access_token", "refresh_token"))
                or not isinstance(data.get("user"), dict)):
            raise LoginRequired("invalid_auth_response", "登录服务没有返回有效凭证", 503)
        self.tokens = {k: data[k] for k in ("access_token", "refresh_token")}
        user = data['user']
        if user.get('id') and getattr(self, '_diagnostics_dir', ''):
            self._diagnostic_account = (user['id'], user.get('username', ''), self._diagnostics_dir)

    def login(self, body):
        name, password = body.get("username"), body.get("password")
        if not isinstance(name, str) or not 3 <= len(name.strip()) <= 64 or not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise LoginRequired("invalid_credentials", "请填写账号和密码", 400)
        with self.network_lock:
            with self.lock:
                generation = self.generation
            # Rejected sign-ins do not revoke the existing session.
            data = self._post("login", {"username": name, "password": password,
                               "device_id": self.device_id(), "device_name": "Respect Studio"})
            with self.lock:
                self._current(generation)
                self._set_tokens(data)
                self.generation += 1
                self.user = None
                self.local_session = secrets.token_urlsafe(32)
            from . import cloud_config, cloud_adapters
            cloud_adapters.clear(self)
            cloud_config.clear(self)
            self._verify()
            with self.lock:
                self._local_require()
                return {"authenticated": True, "user": dict(self.user)}, self.local_session

    def _verify(self):
        with self.network_lock:
            with self.lock:
                if not self.tokens:
                    raise LoginRequired()
                generation = self.generation
                tokens = dict(self.tokens)
            for attempt in range(2):
                try:
                    data = self._post("verify", {"device_id": self.device_id()}, tokens["access_token"])
                    break
                except LoginRequired as exc:
                    with self.lock:
                        self._current(generation)
                    if exc.code == "access_expired" and attempt == 0:
                        try:
                            new = self._post("refresh", {"refresh_token": tokens["refresh_token"],
                                                       "device_id": self.device_id()})
                            with self.lock:
                                self._current(generation)
                                self._set_tokens(new)
                                tokens = dict(self.tokens)
                        except LoginRequired as refresh_error:
                            # Rotation may have succeeded remotely. Never retry the old token.
                            self._clear()
                            if refresh_error.code in ('account_disabled', 'account_expired', 'invalid_session', 'refresh_reused'):
                                raise
                            raise LoginRequired("login_required", "登录续期未完成，请重新登录；已有任务不会重新提交") from None
                        continue
                    if exc.status in (401, 403):
                        self._clear()
                    else:
                        with self.lock:
                            self.checked_until = 0
                            self.last_error, self.retry_at = exc, time.monotonic() + 5
                    raise
            with self.lock:
                self._current(generation)
            if data.get("valid") is not True or not isinstance(data.get("user"), dict):
                raise LoginRequired("invalid_auth_response", "登录服务未确认授权，请重试", 503)
            from . import cloud_config, cloud_usage, cloud_storage, cloud_adapters
            user = {k: data["user"].get(k) for k in ("id", "username", "expires_at")}
            try:
                with stage('adapter_load'):
                    cloud_adapters.install(self, user.get('id') or '', data.get('adapter_config'),
                        lambda checksum: self._post('adapters', {'device_id': self.device_id(), 'sha256': checksum}, tokens['access_token']))
            except ValueError as exc:
                raise LoginRequired('adapters_unavailable', str(exc), 503) from None
            with self.lock:
                self._current(generation)
            try:
                cloud_config.install(self, user.get('id') or '', data.get('provider_config', {}))
                cloud_storage.install(self, user.get('id') or '', data.get('storage_config'))
            except ValueError:
                self._clear()
                raise LoginRequired('invalid_auth_response', '后台服务商或 R2 配置格式不正确，请联系管理员', 503) from None
            with self.lock:
                self._current(generation)
                self.user = user
                self.quota_protocol = data.get('quota_protocol') == 1
                self.billing_protocol = data.get('billing_protocol') == 1
                self.checked_until = time.monotonic() + 60
                self._verified_serial += 1
                self.last_error, self.retry_at = None, 0
            if user.get('id'):
                cloud_diagnostics.activate(self)
                cloud_usage.start_sender(self)
                from . import provider_monitor
                provider_monitor.start(self)

    def storage_ticket(self, body, owner):
        return self._account_request('storage/sign', body, owner)

    def reserve_quota(self, owner, event_id, item=None):
        body = {'event_id': event_id}
        if self.billing_protocol:
            body['item'] = item
        result = self._account_request('quota/reserve', body, owner)
        if result.get('reserved') is not True or result.get('event_id') != event_id:
            raise LoginRequired('quota_unavailable', '服务端未确认生成额度，任务尚未提交', 503)
        return self.billing_protocol

    def _account_request(self, action, body, owner):
        for attempt in range(2):
            with self.lock:
                if not self.tokens or not self.user or self.user.get('id') != owner:
                    raise LoginRequired()
                generation = self.generation
                token = self.tokens['access_token']
                request = dict(body, device_id=self.device_id())
            try:
                result = self._post(action, request, token)
                with self.lock:
                    self._current(generation)
                return result
            except LoginRequired as exc:
                if exc.code != 'access_expired' or attempt:
                    raise
                with self.network_lock:
                    with self.lock:
                        self._current(generation)
                        refresh = self.tokens and self.tokens['access_token'] == token
                    if refresh:
                        self._verify()

    def send_client_report(self, body, owner):
        """Renew only when a user-initiated report meets an expired access token."""
        for attempt in range(2):
            with self.lock:
                if not self.tokens or not self.user or self.user.get('id') != owner:
                    raise LoginRequired('report_account_changed', '请登录原账号后重试')
                generation = self.generation
                token = self.tokens['access_token']
            try:
                return self._post('client-reports', body, token)
            except LoginRequired as exc:
                if attempt or exc.code not in ('access_expired', 'invalid_session'):
                    raise
                with self.network_lock:
                    with self.lock:
                        self._current(generation)
                        if not self.tokens or not self.user or self.user.get('id') != owner:
                            raise LoginRequired('report_account_changed', '请登录原账号后重试')
                        rotated = self.tokens['access_token'] != token
                    # Another request may already have rotated the token. Reuse
                    # its result rather than refreshing the same session twice.
                    if not rotated:
                        if exc.code != 'access_expired':
                            raise
                        self._verify()

    def send_usage(self):
        from . import cloud_usage
        with self.lock:
            if not self.tokens or not self.user or not self.user.get('id'):
                return
            uid, token = self.user['id'], self.tokens['access_token']
        from . import usage_delivery
        # Background reporting never starts a login or version check.
        usage_delivery.send(cloud_usage, uid, self.device_id(), lambda body: self._post('usage', body, token))

    def _local_require(self, cookie=None):
        if (cookie is not None and not self.matches(cookie)) or not self.tokens or self.user is None:
            raise LoginRequired()
        expires = self.user.get('expires_at')
        if expires is not None and time.time() >= expires:
            raise LoginRequired('account_expired', '账号已到期，请联系管理员或点击重新检查连接', 403)

    def require(self, cookie, force=False):
        with self.lock:
            # A forced check can pick up a server-side renewal of an expired account.
            if not self.matches(cookie) or not self.tokens:
                raise LoginRequired()
            if not force:
                self._local_require(cookie)
                return
            serial, generation = self._verified_serial, self.generation
        with timed_lock(self.network_lock, 'session_wait'):
            with self.lock:
                if not self.matches(cookie) or not self.tokens:
                    raise LoginRequired()
                if self.last_error and time.monotonic() < self.retry_at:
                    raise self.last_error
                self._current(generation)
                # Only coalesce work that overlapped a successful verification.
                # A new click still requires a fresh online check.
                if self._verified_serial != serial and time.monotonic() < self.checked_until:
                    self._local_require(cookie)
                    return
            with stage('session_check'):
                self._verify()
            with self.lock:
                self._current(generation)
                self._local_require(cookie)

    def status(self, cookie, force=False):
        try:
            self.require(cookie, force=force)
            with self.lock:
                self._local_require(cookie)
                user = dict(self.user)
            from . import cloud_usage
            return {"authenticated": True, "user": user, "service": AUTH_URL,
                    "usage": cloud_usage.status(user.get('id'))}
        except LoginRequired as exc:
            with self.lock:
                retry = bool(self.tokens and self.matches(cookie))
            return {"authenticated": False, "code": exc.code, "message": str(exc), "can_retry": retry}

    def logout(self, cookie):
        with self.lock:
            if not self.matches(cookie):
                raise LoginRequired()
            old = self.tokens
        self._clear()
        if old:
            self._post("logout", {"refresh_token": old["refresh_token"], "device_id": self.device_id()})
        return {"ok": True}
