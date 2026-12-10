"""Parent-only, bounded subscriptions over serially owned IMAP connections."""
from __future__ import annotations

import email
import hashlib
import hmac
import imaplib
import multiprocessing
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

from mino_scout.plugins import mail_otp as M

_MIN_POLL = 2.0
_MAX_GROUPS = 4
_MAX_ITEMS = 32
_MAX_PER_GROUP = 16
_MAX_FETCH = 24
_MAX_RECEIPT_AGE = 2.0
_MAX_UID = 2**32 - 1
_TOKEN = re.compile(r"[a-f0-9]{32}\Z")
_ADDRESS = re.compile(r"[^\s<>@,;]{1,255}@[^\s<>@,;]{1,253}\Z")
_STATUS_NUMBER = re.compile(rb"\b(UIDNEXT|UIDVALIDITY) ([0-9]{1,10})\b")
_SIZE = re.compile(rb"\bRFC822\.SIZE ([0-9]{1,10})\b")
_PEEK = f"(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({M._HEADER_FIELDS})]<0.16384>)"


def _address(value):
    return (isinstance(value, str) and len(value) <= 320 and _ADDRESS.fullmatch(value) is not None
            and not any(ord(char) < 33 or ord(char) == 127 for char in value))


def _deadline(value):
    return type(value) in (int, float) and 0 < value < 1e16


def _filters(recipient, allow, subject, poll_ms):
    if (not _address(recipient) or not isinstance(allow, (list, tuple)) or len(allow) > 100
            or any(not isinstance(row, str) or not row.strip() or len(row) > 320 for row in allow)
            or not isinstance(subject, str) or len(subject) > 1000
            or type(poll_ms) is not int or not 1 <= poll_ms <= 90_000):
        raise M.MailOtpError("otp_policy_invalid")
    return recipient.casefold(), tuple(row.strip().casefold() for row in allow), subject, max(_MIN_POLL, poll_ms / 1000)


@dataclass(frozen=True)
class Mailbox:
    host: str
    port: int
    inbox: str
    fingerprint: bytes = field(repr=False)
    credential: object = field(repr=False, compare=False)


@dataclass
class _Item:
    token: str
    scope: object = field(repr=False)
    filters: tuple = field(repr=False)
    deadline: float
    expires: float
    live: object = field(repr=False)
    state: str
    since: float
    min_uid: int = 1
    validity: int = 0
    examined: set = field(default_factory=set, repr=False)
    next_poll: float = 0.0
    ended: float = 0.0
    code: bytearray | None = field(default=None, repr=False)
    error: str = ""
    stats: dict = field(default_factory=dict)


@dataclass
class _Group:
    mailbox: Mailbox
    items: dict = field(default_factory=dict, repr=False)
    consumed: dict = field(default_factory=dict, repr=False)
    closing: bool = False


def _wipe(value):
    if value is not None:
        value[:] = b"\0" * len(value)


def _still_live(item):
    try:
        return time.monotonic() < item.deadline and item.live()
    except Exception:
        return False


def _guard(mail, timeout):
    if mail is not None and mail.sock is not None:
        mail.sock.settimeout(timeout)


def _status(mail, timeout):
    _guard(mail, timeout)
    typ, rows = mail.status("INBOX", "(UIDVALIDITY UIDNEXT)")
    if typ != "OK" or len(rows or ()) != 1 or not isinstance(rows[0], bytes) or len(rows[0]) > 4096:
        raise M.MailOtpError("otp_mailbox_boundary_unavailable")
    fields = _STATUS_NUMBER.findall(rows[0])
    values = dict(fields)
    if len(fields) != 2 or set(values) != {b"UIDVALIDITY", b"UIDNEXT"}:
        raise M.MailOtpError("otp_mailbox_boundary_unavailable")
    validity, next_uid = (int(values[k]) for k in (b"UIDVALIDITY", b"UIDNEXT"))
    if not (1 <= validity <= _MAX_UID and 1 <= next_uid <= _MAX_UID):
        raise M.MailOtpError("otp_mailbox_boundary_unavailable")
    return validity, next_uid


def _sender(msg, allowed):
    if not allowed:
        return True
    addresses = {addr.casefold() for _, addr in M.getaddresses(msg.get_all("From", []))}
    return any(a in addresses for a in allowed)


def _headers(rows, uids):
    literals = M._literals_by_uid(rows)
    sizes = {}
    for index, row in enumerate(rows or ()):
        if not isinstance(row, tuple) or not isinstance(row[0], bytes):
            continue
        trailer = rows[index + 1] if index + 1 < len(rows) and isinstance(rows[index + 1], bytes) else b""
        meta = row[0] + b" " + trailer
        uid, size = M._UID_RE.search(meta), _SIZE.search(meta)
        if uid and size:
            sizes[uid[1]] = int(size[1])
    for uid in uids:
        raw, size = literals.get(uid), sizes.get(uid, 0)
        if raw and 0 < len(raw) < 16384 and 0 < size <= M._MAX_MAIL_LITERAL:
            yield uid, email.message_from_bytes(raw)


class MailBroker:
    def __init__(self):
        self._cv = threading.Condition()
        self._groups = {}
        self._tokens = {}
        self._cooldown = {}
        self._search_after = {}
        self._pepper = os.urandom(32)

    def configured(self, core, *, owner="", origin="", override=""):
        """Resolve only the verified node profile, never a worker-supplied credential."""
        if multiprocessing.parent_process() is not None:
            raise M.MailOtpError("otp_broker_unavailable")
        from mino_scout.config import load_config, nexus_origin
        from mino_scout.plugins.paths import profile_id
        from mino_scout.plugins.state import CONFIG_LOCK, plain_value, secret_value

        def identity(config):
            return tuple(config.get(k) for k in ("plugin_owner_user_id", "plugin_owner_nexus", "plugin_storage_version",
                           "authenticated_owner_user_id", "authenticated_nexus_origin", "pending_nexus_url"))

        def credential():
            try:
                with CONFIG_LOCK:
                    config = load_config()
                    if (not getattr(core, "_plugins_ready", False) or config.get("pending_nexus_url")
                            or not config.get("plugin_owner_user_id")
                            or (owner and config.get("plugin_owner_user_id") != owner)
                            or (origin and nexus_origin(config.get("plugin_owner_nexus", "")) != nexus_origin(origin))):
                        raise M.MailOtpError("otp_environment_unavailable")
                    profile = profile_id() or str(config["plugin_owner_user_id"])
                    inbox = plain_value("mail", "gmail", "inbox_address")
                    if not _address(inbox) or override and inbox.casefold() != override.casefold():
                        raise M.MailOtpError("otp_environment_unavailable")
                    host, port = M.parse_imap_host(plain_value("mail", "gmail", "imap_server") or M.DEFAULT_IMAP_HOST)
                    secret = M.normalize_app_password(secret_value(core.node_id, "mail", "gmail", "app_password"))
                    if (not secret or len(secret) > 1024 or identity(load_config()) != identity(config)
                            or not getattr(core, "_plugins_ready", False)):
                        raise M.MailOtpError("otp_environment_unavailable")
                    key = hmac.digest(self._pepper, "\0".join((profile, host, str(port), inbox.casefold(), secret)).encode(), "sha256")
                    return host, port, inbox, key, secret
            except M.MailOtpError:
                raise
            except Exception:
                raise M.MailOtpError("otp_environment_unavailable") from None

        host, port, inbox, key, _ = credential()
        return Mailbox(host, port, inbox, key, credential)

    def submit(self, box, scope, *, filters, deadline, live, prepare=False, expires=None, since=None):
        if multiprocessing.parent_process() is not None:
            raise M.MailOtpError("otp_broker_unavailable")
        if not _deadline(deadline) or time.monotonic() >= deadline:
            raise M.MailOtpError("otp_prepare_timeout" if prepare else "otp_mail_not_received")
        token = uuid.uuid4().hex
        item = _Item(token, scope, filters, deadline, expires if expires is not None else deadline,
                     live, "preparing" if prepare else "waiting", since if since is not None else 0)
        with self._cv:
            group = self._groups.get(box.fingerprint)
            close_until = min(deadline, time.monotonic() + .25)
            while group is not None and group.closing and time.monotonic() < close_until:
                self._cv.wait(max(0, close_until - time.monotonic()))
                group = self._groups.get(box.fingerprint)
            if not _still_live(item):
                raise M.MailOtpError("otp_wait_stopped")
            if group is not None and any(i.filters[0] == filters[0] and i.state != "finished" for i in group.items.values()):
                raise M.MailOtpError("otp_request_in_progress")
            if (len(self._tokens) >= _MAX_ITEMS or (group and (group.closing or len(group.items) >= _MAX_PER_GROUP))
                    or (group is None and len(self._groups) >= _MAX_GROUPS)):
                raise M.MailOtpError("otp_broker_capacity")
            if group is None:
                group = self._groups[box.fingerprint] = _Group(box)
                new = True
            else:
                new = False
            group.items[token] = item
            self._tokens[token] = (group, item)
            if new:
                try:
                    threading.Thread(target=self._own, args=(group,), name="scout-mail-owner", daemon=True).start()
                except Exception:
                    self._remove(group, item)
                    del self._groups[box.fingerprint]
                    raise M.MailOtpError("otp_broker_unavailable") from None
            self._cv.notify_all()
        return token

    def start(self, scope, token, deadline, wait_seconds, *, expected_filters):
        with self._cv:
            group, item = self._lookup(scope, token)
            if item.state != "prepared" or not _still_live(item):
                raise M.MailOtpError("otp_request_expired" if not _still_live(item) else "otp_request_invalid")
            if item.filters != expected_filters:
                raise M.MailOtpError("otp_request_invalid")
            item.state = "waiting"
            item.deadline = min(item.deadline, deadline, time.monotonic() + wait_seconds)
            self._cv.notify_all()

    def poll(self, scope, token):
        with self._cv:
            group, item = self._lookup(scope, token)
            if not _still_live(item) and item.state != "finished":
                if item.state == "waiting" and item.live():
                    self._finish(item, self._empty(item))
                elif item.state == "preparing" and item.live():
                    self._finish(item, "otp_prepare_timeout")
                else:
                    self._remove(group, item)
                    raise M.MailOtpError("otp_wait_stopped")
            result = {"state": item.state, **item.stats}
            if item.state == "prepared":
                result["expires"] = item.deadline
            elif item.state == "finished":
                # Deadline/cancellation is checked again at delivery, not just discovery.
                if item.code is not None and _still_live(item):
                    result["code"] = item.code.decode("ascii")
                else:
                    result["error"] = item.error or "otp_mail_not_received"
                self._remove(group, item)
                self._cv.notify_all()
            return result

    def cancel(self, scope, token):
        with self._cv:
            group, item = self._lookup(scope, token)
            self._remove(group, item)
            self._cv.notify_all()

    def close_scope(self, scope):
        with self._cv:
            for group, item in list(self._tokens.values()):
                if item.scope is scope:
                    self._remove(group, item)
            self._cv.notify_all()

    def _lookup(self, scope, token):
        pair = self._tokens.get(token) if isinstance(token, str) and _TOKEN.fullmatch(token) else None
        if pair is None or pair[1].scope is not scope:
            raise M.MailOtpError("otp_request_invalid")
        return pair

    def _remove(self, group, item):
        _wipe(item.code)
        item.code = None
        group.items.pop(item.token, None)
        self._tokens.pop(item.token, None)

    @staticmethod
    def _finish(item, error="", code=None):
        item.error, item.code, item.state, item.ended = error, code, "finished", time.monotonic()
        item.stats["phase"] = "finished"

    @staticmethod
    def _empty(item):
        return ("otp_mail_code_not_found" if item.stats.get("matched") else
                "otp_mail_filter_no_match" if item.stats.get("messages") else "otp_mail_not_received")

    def _own(self, group):
        mail, validity = None, 0
        with self._cv:
            recovery = self._cooldown.get(group.mailbox.fingerprint, 0.0)
            next_poll = self._search_after.get(group.mailbox.fingerprint, 0.0)
        failures = 0
        phase = {}
        try:
            while True:
                with self._cv:
                    now = time.monotonic()
                    for item in list(group.items.values()):
                        if item.state == "finished":
                            if now - item.ended >= _MAX_RECEIPT_AGE or (item.code is not None and not _still_live(item)):
                                self._remove(group, item)
                        elif not _still_live(item):
                            if item.state == "preparing" and now >= item.deadline:
                                self._finish(item, "otp_prepare_timeout")
                            elif item.state == "waiting" and now >= item.deadline:
                                self._finish(item, self._empty(item))
                            else:
                                self._remove(group, item)
                    active = [i for i in group.items.values() if i.state != "finished"]
                    if not active:
                        if mail is None and group.items:
                            self._cv.wait(.1)
                            continue
                        if not group.items:
                            group.closing = True
                            return
                        to_close, mail = mail, None
                    else:
                        to_close = None
                    prepare = [i for i in active if i.state == "preparing"]
                    waiting = [i for i in active if i.state == "waiting" and now >= i.next_poll]
                    due = bool(prepare or (waiting and now >= next_poll))
                    if active and (not due or now < recovery):
                        self._cv.wait(.1)
                        continue
                if to_close is not None:
                    M._close(to_close)
                    continue
                if not active:
                    continue

                # Socket calls belong only to this group owner and never hold the registry lock.
                timeout = min(25.0, max(.01, max(i.deadline for i in prepare + waiting) - time.monotonic()))
                try:
                    if mail is None:
                        host, port, inbox, fingerprint, secret = group.mailbox.credential()
                        try:
                            if not hmac.compare_digest(fingerprint, group.mailbox.fingerprint):
                                raise M.MailOtpError("otp_environment_unavailable")
                            for item in active:
                                item.stats["connection_attempts"] = item.stats.get("connection_attempts", 0) + 1
                            mail = M._open_inbox(host, port, inbox, secret,
                                guard=lambda m: _guard(m, timeout), io_timeout=lambda: timeout, stats=phase)
                        finally:
                            del secret
                    else:
                        _guard(mail, timeout)
                        if mail.noop()[0] != "OK":
                            raise imaplib.IMAP4.error("NOOP failed")
                    phase["phase"] = "select"
                    validity, min_uid = _status(mail, timeout)
                    if prepare:
                        with self._cv:
                            for item in prepare:
                                if item.token in group.items and _still_live(item):
                                    item.state, item.deadline, item.since = "prepared", item.expires, time.time()
                                    item.validity, item.min_uid = validity, min_uid
                    if waiting and time.monotonic() >= next_poll:
                        with self._cv:
                            due_waiting = []
                            for item in waiting:
                                if item.token not in group.items or not _still_live(item):
                                    continue
                                if item.validity and item.validity != validity:
                                    self._finish(item, "otp_mailbox_changed")
                                else:
                                    item.validity = validity
                                    due_waiting.append(item)
                        if due_waiting:
                            with self._cv:
                                next_poll = time.monotonic() + _MIN_POLL
                                self._search_after[group.mailbox.fingerprint] = next_poll
                                while len(self._search_after) > 64:
                                    self._search_after.pop(next(iter(self._search_after)))
                            self._poll(group, mail, due_waiting, timeout, phase, validity)
                    failures = 0
                except (imaplib.IMAP4.error, OSError, M.MailOtpError) as exc:
                    error, retry = ((str(exc), False) if isinstance(exc, M.MailOtpError)
                                    else M._transport_error(exc, phase.get("phase")))
                    M._close(mail)
                    mail = None
                    failures += 1
                    recovery = time.monotonic() + max(_MIN_POLL, 2.0 ** min(3, failures - 1))
                    with self._cv:
                        if error == "otp_imap_rate_limited":
                            self._cooldown[group.mailbox.fingerprint] = recovery
                            while len(self._cooldown) > 64:
                                self._cooldown.pop(next(iter(self._cooldown)))
                        for item in active:
                            if item.token not in group.items or item.state == "finished":
                                continue
                            item.stats.update(error_code=error, phase=phase.get("phase", "waiting"))
                            if not retry or failures > 2:
                                self._finish(item, error)
                            else:
                                item.stats["reconnects"] = item.stats.get("reconnects", 0) + 1
        except Exception:
            with self._cv:
                for item in group.items.values():
                    if item.state != "finished":
                        self._finish(item, "otp_broker_unavailable")
        finally:
            M._close(mail)
            with self._cv:
                group.closing = True
                self._groups.pop(group.mailbox.fingerprint, None)
                for item in list(group.items.values()):
                    self._remove(group, item)
                self._cv.notify_all()

    def _poll(self, group, mail, waiting, timeout, phase, validity):
        phase["phase"] = "search"
        min_uid = min(i.min_uid for i in waiting)
        search_since = min((i.since for i in waiting), default=0)
        _guard(mail, timeout)
        criteria = f"(UID {min_uid}:*" + (f" SINCE {M._imap_since_date(search_since)}" if search_since else "") + ")"
        typ, data = mail.uid("SEARCH", criteria)
        if typ != "OK":
            raise imaplib.IMAP4.error("UID SEARCH failed")
        pieces = ((data or [None])[0] or b"").split()
        if len(pieces) > 8192 or any(not v.isdigit() or len(v) > 10 or not 1 <= int(v) <= _MAX_UID for v in pieces):
            raise imaplib.IMAP4.error("invalid UID SEARCH")
        candidates = sorted(set(pieces), key=int, reverse=True)
        with self._cv:
            for item in waiting:
                item.next_poll = time.monotonic() + item.filters[3]
                item.stats.update(phase="search", polls=item.stats.get("polls", 0) + 1)
            wanted = [uid for uid in candidates if any(int(uid) >= i.min_uid and uid not in i.examined for i in waiting)][: _MAX_FETCH]
        if not wanted:
            return
        phase["phase"] = "fetch"
        _guard(mail, timeout)
        typ, rows = mail.uid("FETCH", b",".join(wanted).decode("ascii"), _PEEK)
        if typ != "OK":
            raise imaplib.IMAP4.error("UID header FETCH failed")
        for uid, header in _headers(rows, wanted):
            matches = []
            email_time = M._message_datetime(header)
            when = email_time.timestamp() if email_time else None
            with self._cv:
                for item in waiting:
                    if (item.token not in group.items or item.state != "waiting" or not _still_live(item)
                            or uid in item.examined or int(uid) < item.min_uid):
                        continue
                    if item.since and (when is None or when < item.since - 30 or when > time.time() + 30):
                        if when is None or when <= time.time() + 30:
                            item.examined.add(uid)
                        continue
                    recipient, allowed, subject, _ = item.filters
                    item.stats["messages"] = item.stats.get("messages", 0) + 1
                    if (_sender(header, allowed) and M._subject_ok(header, subject)
                            and M._to_recipient_ok(header, recipient)):
                        item.stats.update(phase="fetch", matched=item.stats.get("matched", 0) + 1)
                        matches.append(item)
                    else:
                        item.examined.add(uid)
            if not matches:
                continue
            identity = (validity, uid)
            _guard(mail, timeout)
            typ, body_rows = mail.uid("FETCH", uid.decode("ascii"), "(UID BODY.PEEK[])")
            if typ != "OK":
                raise imaplib.IMAP4.error("UID body FETCH failed")
            body = M._literals_by_uid(body_rows).get(uid)
            if not body:
                continue
            message = email.message_from_bytes(body)
            code = M.extract_otp_from_text(M._collect_text_parts(message), subject=M._decode_mime_header(message.get("Subject") or ""))
            if not (4 <= len(code) <= 8 and code.isascii() and code.isdigit()):
                code = ""
            del body, body_rows
            # Require evidence from the full-message response to agree with the header scan.
            matches = [i for i in matches if _sender(message, i.filters[1])
                       and M._subject_ok(message, i.filters[2]) and M._to_recipient_ok(message, i.filters[0])]
            del message
            with self._cv:
                fresh_code = bool(code and identity not in group.consumed)
                if fresh_code:
                    group.consumed[identity] = None
                    while len(group.consumed) > 1024:
                        group.consumed.pop(next(iter(group.consumed)))
                for item in matches:
                    item.examined.add(uid)
                    if (fresh_code and item.token in group.items and item.state == "waiting" and _still_live(item)):
                        self._finish(item, code=bytearray(code, "ascii"))
                        fresh_code = False
            code = ""


BROKER = MailBroker()


def request_direct(core, params, *, end, stopped, diagnostics):
    """The authenticated plugin's direct calls use the same owner and connection budget."""
    from mino_scout.server_comm.mail_ipc import await_receipt

    scope = object()
    end = min(end, time.monotonic() + int(params.get("max_wait_ms") or 90_000) / 1000)
    if params.get("deadline_ts"):
        end = min(end, time.monotonic() + max(0, params["deadline_ts"] - time.time()))

    def check():
        if stopped():
            raise M.MailOtpError("otp_wait_stopped")

    check()
    manager = getattr(core, "_script_records", None)
    box = BROKER.configured(core, owner=getattr(manager, "owner", ""), origin=getattr(manager, "origin", ""))
    filters = _filters(params.get("to_address") or box.inbox, params.get("from_allowlist", []),
                       params.get("subject_contains", ""), params.get("poll_interval_ms", 200))
    token = BROKER.submit(box, scope, filters=filters, deadline=end, live=lambda: not stopped(),
                          since=params.get("since_ts") or time.time())

    def invoke(op, args, *, deadline):
        if op == "mail.cancel":
            BROKER.cancel(scope, args["request"])
            return {}
        return BROKER.poll(scope, args["request"])

    try:
        return await_receipt(invoke, token, end=end, check=check, diagnostics=diagnostics)
    finally:
        BROKER.close_scope(scope)
