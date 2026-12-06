"""Optimistic-concurrency guarded server-side sessions for Flask.

Enable the guard by setting ``app.config["SESSION_GUARD_DB"]`` to an
absolute path of a SQLite database file (it is created on first use) and
setting ``app.secret_key`` / ``SECRET_KEY``.  The default
:class:`~flask.sessions.SecureCookieSessionInterface` delegates to
:class:`GuardSessionInterface` while the config value is not ``None``.
Omitting the config or setting it to ``None`` keeps Flask's usual signed
cookie sessions.

The cookie only carries a signed, random session id.  Every top-level
session key has a monotonic revision stored alongside the session row.
A save only merges the top-level keys that changed since the session was
opened; if one of those keys was committed by another request in the
meantime (even if its value was changed back), the whole write fails with
:class:`~flask.sessions.SessionConflict`.  ``session.clear()`` revokes the
current id and rotates to a new id when data remains.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import sqlite3
import typing as t

from itsdangerous import BadData
from itsdangerous import URLSafeTimedSerializer

from .sessions import _lazy_sha1
from .sessions import SecureCookieSession
from .sessions import session_json_serializer
from .sessions import SessionConflict
from .sessions import SessionInterface

if t.TYPE_CHECKING:  # pragma: no cover
    from .app import Flask
    from .sessions import SessionMixin
    from .wrappers import Request
    from .wrappers import Response

#: Salt used when signing the session id cookie.  It is distinct from the
#: salt used for the legacy whole-data cookie payload.
ID_SALT = "flask-session-guard-id"

#: Random bytes used for a new session id.  32 bytes = 256 bits, which is
#: above the required 128 bits of randomness.
ID_RANDOM_BYTES = 32

#: SQLite lock wait time in milliseconds.  Writes are short transactions,
#: so this mostly helps when several processes/threads commit at once.
BUSY_TIMEOUT_MS = 10_000

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS guard_session (
    sid         TEXT PRIMARY KEY,
    data        TEXT NOT NULL,
    versions    TEXT NOT NULL DEFAULT '{}',
    revoked     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
)
"""


def new_session_id() -> str:
    """Return a fresh random session id (hex encoding of 256 random bits)."""
    return secrets.token_hex(ID_RANDOM_BYTES)


def validate_db_path(path: t.Any) -> str:
    """Validate the ``SESSION_GUARD_DB`` value.

    The value must be a non-empty :class:`str` containing an absolute
    filesystem path.  Anything else is a configuration error and raises
    :class:`ValueError` when a session is opened.
    """

    if not isinstance(path, str) or not path or not os.path.isabs(path):
        raise ValueError(
            "SESSION_GUARD_DB must be an absolute path string pointing to a "
            f"SQLite database file, got {path!r}."
        )

    if "\x00" in path:
        raise ValueError(
            f"SESSION_GUARD_DB path must not contain NUL characters: {path!r}."
        )

    return path


def _connect(path: str) -> sqlite3.Connection:
    """Open a short-lived autocommit-mode connection with the schema."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute(_SCHEMA_SQL)
    return conn


class GuardSession(SecureCookieSession):
    """Session mapping used by :class:`GuardSessionInterface`.

    The per-request guard state (open-time snapshot, observed key
    revisions, the live id, ...) is stored on ``guard_state``.  Calling
    :meth:`clear` records that the id must be revoked and rotated.
    """

    #: Set by the interface in :meth:`GuardSessionInterface.open_session`.
    guard_state: dict[str, t.Any] | None = None

    def clear(self) -> None:  # type: ignore[override]
        state = self.guard_state
        if state is not None:
            state["cleared"] = True
        super().clear()


class GuardSessionInterface(SessionInterface):
    """Server-side SQLite session interface with per-key optimistic locks.

    The database path is normally provided through
    ``app.config["SESSION_GUARD_DB"]``.  An optional ``db_path`` constructor
    argument can be used when assigning the interface directly
    (``app.session_interface = GuardSessionInterface("/abs/path.db")``);
    the config value takes precedence when set.
    """

    session_class = GuardSession

    #: The signing salt for the id-only cookie.
    id_salt = ID_SALT

    def __init__(self, db_path: str | os.PathLike[str] | None = None) -> None:
        super().__init__()
        self.constructor_db_path: str | None = (
            os.fspath(db_path) if db_path is not None else None
        )

    def get_id_signer(self, app: Flask) -> URLSafeTimedSerializer | None:
        """Build the serializer used to sign/verify the session id cookie.

        The current ``SECRET_KEY`` is the primary key; configured
        ``SECRET_KEY_FALLBACKS`` are accepted so rotated keys still verify
        ids issued earlier.  Returns ``None`` when no secret key is set.
        """
        if not app.secret_key:
            return None

        keys: list[str | bytes] = []

        if fallbacks := app.config.get("SECRET_KEY_FALLBACKS"):
            keys.extend(fallbacks)

        keys.append(app.secret_key)  # current key, same ordering as the
        # default SecureCookieSessionInterface serializer.

        return URLSafeTimedSerializer(
            keys,  # type: ignore[arg-type]
            salt=self.id_salt,
            signer_kwargs={
                "key_derivation": "hmac",
                "digest_method": _lazy_sha1,
            },
        )

    # -- cookie attribute helpers -------------------------------------

    def _cookie_attributes(self, app: Flask) -> dict[str, t.Any]:
        """All cookie attributes except name/value/expires."""
        return {
            "domain": self.get_cookie_domain(app),
            "path": self.get_cookie_path(app),
            "secure": self.get_cookie_secure(app),
            "partitioned": self.get_cookie_partitioned(app),
            "samesite": self.get_cookie_samesite(app),
            "httponly": self.get_cookie_httponly(app),
        }

    def _issue_id_cookie(
        self,
        app: Flask,
        response: Response,
        name: str,
        sid: str,
        attributes: dict[str, t.Any],
    ) -> None:
        signer = self.get_id_signer(app)

        if signer is None:  # pragma: no cover - validated at open
            raise ValueError(
                "SESSION_GUARD_DB requires SECRET_KEY to be set before "
                "opening a session."
            )

        value = signer.dumps(sid)
        # Permanent sessions are rejected at save time, so the id cookie
        # is always a browser-session cookie (no Expires/Max-Age).
        response.set_cookie(name, value, **attributes)

    def _delete_id_cookie(
        self, response: Response, name: str, attributes: dict[str, t.Any]
    ) -> None:
        response.delete_cookie(name, **attributes)

    # -- storage helpers ----------------------------------------------

    def _load_row(
        self, path: str, sid: str
    ) -> tuple[dict[str, t.Any] | None, dict[str, int] | None]:
        """Load the data and key revisions of a live session id.

        Returns ``(None, None)`` when the id does not exist or has been
        revoked.  The two reads happen inside one read transaction so the
        snapshot data and revisions are consistent.
        """
        conn = _connect(path)
        try:
            conn.execute("BEGIN")
            try:
                row = conn.execute(
                    "SELECT data, versions, revoked FROM guard_session WHERE sid = ?",
                    (sid,),
                ).fetchone()

                if row is None or row["revoked"]:
                    conn.execute("COMMIT")
                    return None, None

                data = session_json_serializer.loads(row["data"])
                versions = json.loads(row["versions"] or "{}")
                conn.execute("COMMIT")
                return data, versions
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @staticmethod
    def _insert_session(
        conn: sqlite3.Connection, sid: str, data: dict[str, t.Any]
    ) -> None:
        versions = {str(key): 1 for key in data}
        conn.execute(
            "INSERT INTO guard_session (sid, data, versions, revoked) "
            "VALUES (?, ?, ?, 0)",
            (
                sid,
                session_json_serializer.dumps(data),
                json.dumps(versions, separators=(",", ":")),
            ),
        )

    # -- SessionInterface API ------------------------------------------

    def open_session(self, app: Flask, request: Request) -> GuardSession:
        # Configuration errors are raised while opening the session, as
        # required, rather than degrading to a null session.
        configured_path = app.config.get("SESSION_GUARD_DB")
        if configured_path is None and self.constructor_db_path is not None:
            configured_path = self.constructor_db_path
        path = validate_db_path(configured_path)

        signer = self.get_id_signer(app)
        if signer is None:
            raise ValueError(
                "SESSION_GUARD_DB requires the application SECRET_KEY "
                "(or app.secret_key) to be set."
            )

        cookie_name = self.get_cookie_name(app)
        raw_cookie = request.cookies.get(cookie_name)

        cookie_sid: str | None = None
        if raw_cookie:
            try:
                payload = signer.loads(raw_cookie)
            except BadData:
                # BadSignature (tampered/expired) and BadPayload (malformed)
                # both mean the id cannot be trusted: start empty.
                payload = None

            if isinstance(payload, str) and payload:
                cookie_sid = payload

        snapshot: dict[str, t.Any] = {}
        observed_versions: dict[str, int] = {}
        live_sid: str | None = None

        if cookie_sid is not None:
            data, versions = self._load_row(path, cookie_sid)
            if data is not None:
                live_sid = cookie_sid
                # Deep copy so in-place mutation of nested objects in the
                # live session cannot change the comparison snapshot.
                snapshot = copy.deepcopy(data)
                observed_versions = dict(versions)

        session = self.session_class(data if live_sid is not None else None)
        session.guard_state = {
            "path": path,
            # The unsigned id carried by a validly signed cookie, even if
            # the database row is missing or revoked.
            "cookie_sid": cookie_sid,
            # The id whose row existed (and was not revoked) at open.
            "sid": live_sid,
            "snapshot": snapshot,
            "versions": observed_versions,
            "cleared": False,
            # Set when a save already raised SessionConflict, so the
            # framework's error-path re-finalization does not retry it.
            "conflict": False,
        }
        session.new = live_sid is None  # type: ignore[attr-defined]
        return session

    def save_session(
        self, app: Flask, session: SessionMixin, response: Response
    ) -> None:
        name = self.get_cookie_name(app)
        attributes = self._cookie_attributes(app)

        # Mirror the default interface: accessing the session adds Vary.
        if session.accessed:
            response.vary.add("Cookie")

        state = getattr(session, "guard_state", None)
        if not isinstance(session, GuardSession) or state is None:
            # A session not opened by this interface has no guard state;
            # there is nothing to persist here.
            return

        if state["conflict"]:
            # This save already failed with SessionConflict and Flask is
            # re-running response finalization for the error response.
            return

        if session.permanent:
            raise ValueError(
                "Permanent sessions are not supported with "
                "SESSION_GUARD_DB; do not set session.permanent."
            )

        current = dict(session)
        snapshot: dict[str, t.Any] = state["snapshot"]

        # Find every top-level key added, removed, or changed according to
        # Python equality.  A deepcopy snapshot makes in-place mutation of
        # nested values visible as a changed top-level key.
        changed: dict[str, tuple[str, t.Any]] = {}
        for key in snapshot.keys() | current.keys():
            in_snapshot = key in snapshot
            in_current = key in current

            if not in_snapshot:
                changed[key] = ("add", current[key])
            elif not in_current:
                changed[key] = ("remove", None)
            elif snapshot[key] != current[key]:
                changed[key] = ("change", current[key])

        cleared = bool(state["cleared"])
        sid: str | None = state["sid"]

        # Nothing changed and clear() was not called: do not touch the DB
        # or the cookie.
        if not cleared and not changed:
            return

        path: str = state["path"]
        conn = _connect(path)

        try:
            # IMMEDIATE acquires the write lock up front so the conflict
            # check and the merge commit are atomic across processes.
            conn.execute("BEGIN IMMEDIATE")

            if cleared:
                # clear() revokes the id opened with the request.  This is
                # a wholesale reset: a normal write committed by another
                # request first does not stop the revocation.  Only an id
                # that was already revoked (or disappeared) conflicts.
                if sid is not None:
                    row = conn.execute(
                        "SELECT revoked FROM guard_session WHERE sid = ?",
                        (sid,),
                    ).fetchone()

                    if row is None or row["revoked"]:
                        raise SessionConflict(
                            "The session id was revoked by another request."
                        )

                    conn.execute(
                        "UPDATE guard_session SET revoked = 1, "
                        "updated_at = datetime('now') WHERE sid = ?",
                        (sid,),
                    )

                if current:
                    # Data was added after clear(): persist it under a new
                    # id together with the revocation of the old one.
                    new_sid = new_session_id()
                    self._insert_session(conn, new_sid, current)
                    conn.commit()
                    self._issue_id_cookie(app, response, name, new_sid, attributes)
                else:
                    # Empty after clear(): commit the revocation and remove
                    # the original cookie using the normal cookie attributes.
                    conn.commit()
                    self._delete_id_cookie(response, name, attributes)

                return

            if sid is None:
                # The session started empty (no cookie, bad signature, or
                # the id did not exist / was revoked).  Saving non-empty
                # data creates a fresh id with >=128 bits of randomness and
                # issues the cookie.
                new_sid = new_session_id()
                self._insert_session(conn, new_sid, current)
                conn.commit()
                self._issue_id_cookie(app, response, name, new_sid, attributes)
                return

            # Update an existing id: merge only the changed top-level keys.
            row = conn.execute(
                "SELECT data, versions, revoked FROM guard_session WHERE sid = ?",
                (sid,),
            ).fetchone()

            if row is None or row["revoked"]:
                raise SessionConflict("The session id was revoked by another request.")

            observed_versions: dict[str, int] = state["versions"]
            committed_versions = json.loads(row["versions"] or "{}")

            # Optimistic check per changed key.  Revisions are bumped on
            # every commit that touches a key, so a concurrent change that
            # was later changed back still leaves a mismatch.
            for key in changed:
                if committed_versions.get(key, 0) != observed_versions.get(key, 0):
                    raise SessionConflict(
                        f"Session key {key!r} was modified after this "
                        "request opened the session."
                    )

            stored = session_json_serializer.loads(row["data"])

            for key, (operation, value) in changed.items():
                if operation == "remove":
                    stored.pop(key, None)
                else:
                    stored[key] = value

                committed_versions[key] = int(committed_versions.get(key, 0)) + 1

            conn.execute(
                "UPDATE guard_session SET data = ?, versions = ?, "
                "updated_at = datetime('now') WHERE sid = ?",
                (
                    session_json_serializer.dumps(stored),
                    json.dumps(committed_versions, separators=(",", ":")),
                    sid,
                ),
            )
            conn.commit()
            # Existing id: never resend the cookie.

        except SessionConflict:
            conn.rollback()
            state["conflict"] = True
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


#: Shared stateless interface instance used by the default interface's
#: config-driven delegation.
guard_session_interface = GuardSessionInterface()
