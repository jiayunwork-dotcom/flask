"""Tests for the SESSION_GUARD_DB optimistic-concurrency session guard.

Covers the contract from the task specification:

* config validation (absolute path string + SECRET_KEY) at open time;
* id-only signed cookies with >=128 bits of randomness;
* snapshot loading, missing/bad-signature/unknown-id -> empty session;
* Python-equality top-level diff including in-place nested mutation;
* per-key optimistic revisions, merge of only changed keys,
  conflict even when a key was changed back;
* deleting the last key keeps the id; no write without changes/clear;
* clear() revocation + rotation / cookie deletion semantics;
* conflict on revoked ids for both write and clear;
* short-lived transactions so a stuck view does not block others;
* cross-process / restart sharing via SQLite + shared secret;
* after_request mutations; HTTP 409 body/header contract;
* session_transaction raising flask.sessions.SessionConflict on exit;
* Vary: Cookie and ValueError for permanent sessions.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading

import pytest

from flask import Flask
from flask import jsonify
from flask import session
from flask.session_guard import guard_session_interface
from flask.sessions import SessionConflict

SECRET = "guard-test-secret-key-0123456789abcdef"


def make_app(db_path=None, secret=SECRET, **config):
    app = Flask(__name__)
    app.config["TESTING"] = True
    if secret is not None:
        app.config["SECRET_KEY"] = secret
    if db_path is not None:
        app.config["SESSION_GUARD_DB"] = db_path
    app.config.update(config)

    @app.route("/dump")
    def dump():
        return jsonify(dict(session))

    @app.route("/set/<key>/<value>")
    def set_key(key, value):
        session[key] = value
        return "ok"

    @app.route("/clear")
    def clear():
        session.clear()
        return "cleared"

    @app.route("/reset")
    def reset():
        # clear() followed by data in the same request: revoke old id and
        # store the remaining data under a fresh id.
        session.clear()
        session["fresh"] = "yes"
        return "reset"

    @app.route("/permanent")
    def permanent():
        session.permanent = True
        return "perm"

    @app.route("/http-conflict")
    def http_conflict():
        state = session.guard_state
        sid = state["sid"]
        session["k"] = "view-value"
        # Simulate another commit that touched key 'k' after this request
        # opened its snapshot (a monotonic revision bump).
        conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            row = conn.execute(
                "SELECT versions FROM guard_session WHERE sid = ?", (sid,)
            ).fetchone()
            versions = json.loads(row[0])
            versions["k"] = versions.get("k", 0) + 1
            conn.execute(
                "UPDATE guard_session SET versions = ? WHERE sid = ?",
                (json.dumps(versions), sid),
            )
        finally:
            conn.close()
        return "should-not-succeed"

    @app.route("/stuck")
    def stuck():
        _ = session.get("x")
        entered.set()
        release.wait(10)
        return "stuck-done"

    entered = threading.Event()
    release = threading.Event()
    app.test_events = {"entered": entered, "release": release}

    return app


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "session_guard.db")


@pytest.fixture
def app(db_path):
    return make_app(db_path)


@pytest.fixture
def client(app):
    return app.test_client()


def cookie_token(response, name="session"):
    for header in response.headers.getlist("Set-Cookie"):
        prefix = f"{name}="
        if header.startswith(prefix):
            return header[len(prefix) :].split(";", 1)[0]
    return None


def decode_id(app, token):
    return guard_session_interface.get_id_signer(app).loads(token)


def read_rows(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT sid, data, versions, revoked FROM guard_session"
        ).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_default_config_keeps_legacy_cookie_sessions(tmp_path):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = SECRET

    @app.route("/set")
    def set_legacy():
        session["answer"] = 42
        return "ok"

    client = app.test_client()
    response = client.get("/set")
    assert response.status_code == 200
    token = cookie_token(response)
    assert token is not None

    # The default serializer signs the whole mapping, not an id.
    signer = app.session_interface.get_signing_serializer(app)
    assert signer.loads(token) == {"answer": 42}
    assert app.config["SESSION_GUARD_DB"] is None


def test_explicit_none_keeps_legacy_sessions(tmp_path):
    app = make_app(None)
    app.config["SESSION_GUARD_DB"] = None
    client = app.test_client()
    response = client.get("/set/a/1")
    token = cookie_token(response)
    signer = app.session_interface.get_signing_serializer(app)
    assert signer.loads(token) == {"a": "1"}


@pytest.mark.parametrize(
    "bad_path",
    [
        "relative/db.sqlite",
        "db.sqlite",
        "",
        123,
        b"/tmp/bytes-path.db",
        None,  # None disables the guard, handled separately below
    ],
)
def test_invalid_path_raises_value_error_at_open(tmp_path, bad_path):
    if bad_path is None:
        # None means "guard disabled", not an invalid path.
        app = make_app(None)
        app.config["SESSION_GUARD_DB"] = None
        assert app.test_client().get("/dump").status_code == 200
        return

    app = make_app(bad_path)
    with pytest.raises(ValueError, match="SESSION_GUARD_DB"):
        app.test_client().get("/dump")


def test_missing_secret_key_raises_value_error_at_open(tmp_path):
    path = str(tmp_path / "guard.db")
    app = make_app(path, secret=None)
    with pytest.raises(ValueError, match="SECRET_KEY"):
        app.test_client().get("/dump")
    # The database must not have been created before validation failed.
    assert not os.path.exists(path)


def test_invalid_path_does_not_create_database(tmp_path):
    app = make_app("relative/guard.db")
    with pytest.raises(ValueError):
        app.test_client().get("/dump")
    assert not os.path.exists(os.path.join(os.getcwd(), "relative"))


# ---------------------------------------------------------------------------
# Cookie / id basics
# ---------------------------------------------------------------------------


def test_new_session_issues_signed_random_id_cookie(app, client, db_path):
    response = client.get("/set/user/alice")
    assert response.status_code == 200
    headers = response.headers.getlist("Set-Cookie")
    assert len(headers) == 1
    header = headers[0]
    assert header.startswith("session=")
    assert "HttpOnly" in header
    assert "Path=/" in header

    token = cookie_token(response)
    sid = decode_id(app, token)
    # 32 random bytes -> 64 hex chars, well above 128 bits.
    assert isinstance(sid, str)
    assert len(sid) == 64
    int(sid, 16)

    # The cookie carries only the id: the session value is not in it, and
    # the legacy whole-data cookie serializer cannot verify this token.
    assert "alice" not in token
    legacy = app.session_interface.get_signing_serializer(app)
    from itsdangerous import BadSignature

    with pytest.raises(BadSignature):
        legacy.loads(token)

    rows = read_rows(db_path)
    assert len(rows) == 1
    assert rows[0][0] == sid
    assert json.loads(rows[0][1]) == {"user": "alice"}
    assert rows[0][3] == 0


def test_random_ids_are_unique(app, client):
    tokens = set()
    for _ in range(5):
        c = app.test_client()
        r = c.get("/set/i/1")
        tokens.add(decode_id(app, cookie_token(r)))
    assert len(tokens) == 5


def test_read_existing_session_and_update_does_not_resend_cookie(app, client, db_path):
    r = client.get("/set/user/alice")
    sid = decode_id(app, cookie_token(r))

    r = client.get("/dump")
    assert r.status_code == 200
    assert r.get_json() == {"user": "alice"}
    # Read-only request: no Set-Cookie at all.
    assert r.headers.getlist("Set-Cookie") == []
    assert "Cookie" in r.headers.get("Vary", "")

    r = client.get("/set/user/bob")
    assert r.status_code == 200
    # Updating an existing id never reissues the cookie.
    assert r.headers.getlist("Set-Cookie") == []
    assert r.get_json() is None  # route returns plain "ok"

    r = client.get("/dump")
    assert r.get_json() == {"user": "bob"}

    rows = read_rows(db_path)
    assert len(rows) == 1
    assert rows[0][0] == sid  # same id, updated row


def test_missing_or_bad_cookie_starts_empty(app, db_path):
    client = app.test_client()

    # No cookie.
    r = client.get("/dump")
    assert r.status_code == 200
    assert r.get_json() == {}

    # Garbage signature (injected through the client cookie jar, which is
    # the supported way to send a cookie with the Werkzeug test client).
    client.set_cookie("session", "not-a-valid-token")
    r = client.get("/dump")
    assert r.get_json() == {}

    # Valid signature but unknown id.
    signer = guard_session_interface.get_id_signer(app)
    unknown = signer.dumps("does-not-exist-id")
    client.set_cookie("session", unknown)
    r = client.get("/dump")
    assert r.get_json() == {}

    # Writing under an unknown id mints a fresh id and cookie.
    r = client.get("/set/k/v")
    new_token = cookie_token(r)
    new_sid = decode_id(app, new_token)
    assert new_sid != "does-not-exist-id"
    rows = read_rows(db_path)
    assert [row[0] for row in rows] == [new_sid]


def test_custom_cookie_name_and_attributes(tmp_path):
    app = make_app(
        str(tmp_path / "g.db"),
        SESSION_COOKIE_NAME="guardid",
        SESSION_COOKIE_PATH="/app",
        SESSION_COOKIE_SAMESITE="Lax",
    )
    client = app.test_client()
    r = client.get("/set/a/1")
    header = r.headers.getlist("Set-Cookie")[0]
    assert header.startswith("guardid=")
    assert "Path=/app" in header
    assert "SameSite=Lax" in header
    assert "HttpOnly" in header

    token = cookie_token(r, name="guardid")
    # Send the id cookie for the request; deletion uses the configured name
    # and attributes (Path=/app is reflected on the delete cookie).
    client.set_cookie("guardid", token, path="/")
    r = client.get("/clear")
    del_header = r.headers.getlist("Set-Cookie")[0]
    assert del_header.startswith("guardid=;")
    assert "Path=/app" in del_header
    assert "SameSite=Lax" in del_header
    assert "HttpOnly" in del_header
    assert "Max-Age=0" in del_header or "Expires=" in del_header


def test_explicit_interface_assignment(tmp_path):
    from flask.sessions import GuardSessionInterface

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=SECRET, SESSION_GUARD_DB=str(tmp_path / "g.db"), TESTING=True
    )
    app.session_interface = GuardSessionInterface()

    @app.route("/dump")
    def dump():
        return jsonify(dict(session))

    @app.route("/set")
    def setv():
        session["a"] = 1
        return "ok"

    client = app.test_client()
    r = client.get("/set")
    assert r.status_code == 200
    assert cookie_token(r) is not None
    assert client.get("/dump").get_json() == {"a": 1}


# ---------------------------------------------------------------------------
# Diff / merge / conflict
# ---------------------------------------------------------------------------


def seed_session(client, **data):
    with client.session_transaction() as sess:
        for key, value in data.items():
            sess[key] = value


def test_top_level_diff_add_remove_change(client):
    seed_session(client, a=1, b=2, c=3)

    with client.session_transaction() as s:
        s["a"] = 10  # changed
        del s["b"]  # removed
        s["d"] = 4  # added
        # c untouched

    with client.session_transaction() as s:
        assert dict(s) == {"a": 10, "c": 3, "d": 4}


def test_in_place_nested_mutation_is_detected(client):
    seed_session(client, obj={"x": [1, 2]})

    with client.session_transaction() as s:
        s["obj"]["x"].append(3)

    with client.session_transaction() as s:
        assert s["obj"] == {"x": [1, 2, 3]}


def test_concurrent_different_keys_both_merge(client):
    seed_session(client, a=1, b=2)

    with client.session_transaction() as s1:
        with client.session_transaction() as s2:
            s2["b"] = 20
            s2["c"] = 30  # concurrently added key
        s1["a"] = 10

    with client.session_transaction() as s:
        assert dict(s) == {"a": 10, "b": 20, "c": 30}


def test_same_key_concurrent_commit_conflicts(client):
    seed_session(client, k=1)

    with pytest.raises(SessionConflict):
        with client.session_transaction() as s1:
            with client.session_transaction() as s2:
                s2["k"] = 2
            s1["k"] = 3

    # The winner's commit is what is persisted.
    r = client.get("/dump")
    assert r.get_json() == {"k": 2}


def test_conflict_even_if_key_changed_back(client):
    seed_session(client, k=1)

    with pytest.raises(SessionConflict):
        with client.session_transaction() as s1:
            # Two other commits touch k, the second restoring the old value.
            with client.session_transaction() as s2:
                s2["k"] = 2
            with client.session_transaction() as s3:
                s3["k"] = 1
            s1["k"] = 99

    r = client.get("/dump")
    assert r.get_json() == {"k": 1}


def test_conflict_whole_write_atomic(client, db_path):
    seed_session(client, k=1, other="keep")

    with pytest.raises(SessionConflict):
        with client.session_transaction() as s1:
            with client.session_transaction() as s2:
                s2["k"] = 2
            s1["k"] = 3
            s1["new"] = "lost"

    data = json.loads(read_rows(db_path)[0][1])
    # The concurrent winner's k=2 stands; the loser's whole write is gone.
    assert data == {"k": 2, "other": "keep"}
    assert "new" not in data


def test_deleting_last_key_keeps_id(app, client, db_path):
    seed_session(client, only=1)
    sid_before = read_rows(db_path)[0][0]

    with client.session_transaction() as s:
        del s["only"]

    rows = read_rows(db_path)
    assert len(rows) == 1
    assert rows[0][0] == sid_before  # id retained
    assert json.loads(rows[0][1]) == {}

    # The cookie is not reissued on this update, and the same id accepts
    # new data afterwards.
    r = client.get("/dump")
    assert r.get_json() == {}

    with client.session_transaction() as s:
        s["next"] = 5

    rows = read_rows(db_path)
    assert len(rows) == 1
    assert rows[0][0] == sid_before
    assert json.loads(rows[0][1]) == {"next": 5}


def test_no_change_no_write(client, monkeypatch):
    seed_session(client, a=1)

    import flask.session_guard as guard_module

    calls = 0
    original_connect = guard_module._connect

    def counting_connect(path):
        nonlocal calls
        calls += 1
        return original_connect(path)

    monkeypatch.setattr(guard_module, "_connect", counting_connect)

    # A session_transaction opens the session twice (once while pushing the
    # request context, once explicitly for the yielded object); the
    # read-only save itself must not connect/write.
    with client.session_transaction() as s:
        assert s["a"] == 1
    assert calls == 2

    # A real write adds the two opens plus one save connection.
    before = calls
    with client.session_transaction() as s:
        s["a"] = 2
    assert calls == before + 3


# ---------------------------------------------------------------------------
# clear() / revocation / rotation
# ---------------------------------------------------------------------------


def test_clear_empty_revokes_id_and_deletes_cookie(app, client, db_path):
    seed_session(client, a=1)
    sid = read_rows(db_path)[0][0]

    r = client.get("/clear")
    assert r.status_code == 200
    cookie_header = r.headers.getlist("Set-Cookie")[0]
    assert cookie_header.startswith("session=;")
    assert "Max-Age=0" in cookie_header or "Expires=Thu, 01 Jan 1970" in cookie_header
    assert "Path=/" in cookie_header

    row = read_rows(db_path)[0]
    assert row[0] == sid
    assert row[3] == 1  # revoked

    # The client jar dropped the cookie; either way the id is revoked.
    r = client.get("/dump")
    assert r.get_json() == {}

    # A later write starts a fresh id.
    r = client.get("/set/new/1")
    new_sid = decode_id(app, cookie_token(r))
    assert new_sid != sid
    rows = read_rows(db_path)
    assert {row[0]: row[3] for row in rows} == {sid: 1, new_sid: 0}


def test_clear_then_data_rotates_to_new_id(app, client, db_path):
    seed_session(client, a=1)
    old_sid = read_rows(db_path)[0][0]

    r = client.get("/reset")
    assert r.status_code == 200
    new_token = cookie_token(r)
    new_sid = decode_id(app, new_token)
    assert new_sid != old_sid

    rows = {row[0]: row for row in read_rows(db_path)}
    assert rows[old_sid][3] == 1
    assert rows[new_sid][3] == 0
    assert json.loads(rows[new_sid][1]) == {"fresh": "yes"}

    assert client.get("/dump").get_json() == {"fresh": "yes"}


def test_clear_conflicts_when_id_already_revoked(client):
    seed_session(client, a=1)

    with pytest.raises(SessionConflict):
        with client.session_transaction() as s1:
            with client.session_transaction() as s2:
                s2.clear()  # revokes the id first
            s1.clear()  # stale open id is already revoked


def test_write_conflicts_when_id_revoked(client):
    seed_session(client, a=1)

    with pytest.raises(SessionConflict):
        with client.session_transaction() as s1:
            with client.session_transaction() as s2:
                s2.clear()
            s1["a"] = 2


def test_clear_proceeds_after_another_normal_commit(client):
    seed_session(client, a=1)

    with client.session_transaction() as s1:
        with client.session_transaction() as s2:
            s2["a"] = 2  # normal update commit, same id
        s1.clear()
        s1["b"] = 3  # data after clear -> rotate

    r = client.get("/dump")
    assert r.get_json() == {"b": 3}

    rows = read_rows(client.application.config["SESSION_GUARD_DB"])
    revoked = {row[0]: row[3] for row in rows}
    assert sum(revoked.values()) == 1  # old id revoked
    live = [row for row in rows if row[3] == 0]
    assert len(live) == 1
    assert json.loads(live[0][1]) == {"b": 3}


# ---------------------------------------------------------------------------
# HTTP contract
# ---------------------------------------------------------------------------


def test_http_conflict_returns_409_body_and_no_cookie(app, client):
    seed_session(client, k=1)

    r = client.get("/http-conflict")
    assert r.status_code == 409
    assert r.data == b"Session conflict"
    assert r.headers.getlist("Set-Cookie") == []
    assert "Cookie" in r.headers.get("Vary", "")
    assert r.headers.get("Content-Type", "").startswith("text/html")

    # Losing write did not overwrite committed data.
    assert client.get("/dump").get_json() == {"k": 1}


def test_after_request_mutation_is_persisted(db_path):
    app = make_app(db_path)

    @app.after_request
    def add_session_key(response):
        session["from_after_request"] = True
        return response

    client = app.test_client()
    r = client.get("/dump")
    assert r.status_code == 200
    assert r.get_json() == {}  # the mutation happens during finalization
    r = client.get("/dump")
    assert r.get_json() == {"from_after_request": True}


def test_after_request_clear_is_honored(db_path):
    app = make_app(db_path)
    clear_enabled = {"on": False}

    @app.after_request
    def clear_session(response):
        # Registered before the first request (Flask forbids registering
        # after the app has handled a request); gate it so the setup
        # transaction is not affected.
        if clear_enabled["on"]:
            session.clear()
        return response

    client = app.test_client()
    seed_session(client, a=1)  # via session_transaction, no after_request

    clear_enabled["on"] = True
    r = client.get("/dump")
    assert r.status_code == 200
    assert r.headers.getlist("Set-Cookie")  # deletion cookie emitted

    clear_enabled["on"] = False
    assert client.get("/dump").get_json() == {}


def test_permanent_session_raises_value_error_in_transaction(client):
    with pytest.raises(ValueError, match="[Pp]ermanent"):
        with client.session_transaction() as s:
            s.permanent = True


def test_permanent_session_raises_value_error_over_http(app, client):
    with pytest.raises(ValueError, match="[Pp]ermanent"):
        client.get("/permanent")


# ---------------------------------------------------------------------------
# Concurrency / processes / persistence
# ---------------------------------------------------------------------------


def test_stuck_view_does_not_block_other_requests(app, client, db_path):
    r = client.get("/set/x/1")
    token = cookie_token(r)
    assert token

    result = {}

    def stuck_request():
        other = app.test_client()
        other.set_cookie("session", token)
        resp = other.get("/stuck")
        result["status"] = resp.status_code

    thread = threading.Thread(target=stuck_request)
    thread.start()
    assert app.test_events["entered"].wait(10)

    # While the stuck view is paused (and holds no DB transaction), another
    # request on the same session commits successfully.
    write_response = client.get("/set/y/2")
    assert write_response.status_code == 200

    app.test_events["release"].set()
    thread.join(10)
    assert not thread.is_alive()
    assert result["status"] == 200

    data = json.loads(read_rows(db_path)[0][1])
    assert data == {"x": "1", "y": "2"}


PEER_CODE = """
import sys
from flask import Flask, session, jsonify

db_path, secret, token, action = sys.argv[1:5]
app = Flask(__name__)
app.config.update(SECRET_KEY=secret, SESSION_GUARD_DB=db_path)

@app.route("/dump")
def dump():
    return jsonify(dict(session))

@app.route("/write")
def write():
    session["peer"] = "from-other-process"
    return "ok"

@app.route("/clear")
def clear():
    session.clear()
    return "cleared"

client = app.test_client()
# The Werkzeug test client cookie jar (not a raw Cookie header) carries
# the signed id into the request.
client.set_cookie("session", token)
if action == "write":
    r = client.get("/write")
    print("WRITE", r.status_code)
elif action == "clear":
    r = client.get("/clear")
    print("CLEAR", r.status_code)
else:
    r = client.get("/dump")
    print("DUMP", r.status_code, r.data.decode())
"""


def run_peer(db_path, secret, token, action):
    proc = subprocess.run(
        [sys.executable, "-c", PEER_CODE, db_path, secret, token, action],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_cross_process_commit_revocation_and_restart(tmp_path):
    db_path = str(tmp_path / "shared.db")
    app = make_app(db_path)
    client = app.test_client()
    r = client.get("/set/shared/v1")
    token = cookie_token(r)
    old_sid = decode_id(app, token)

    # Another process commits a key onto the same id.
    out = run_peer(db_path, SECRET, token, "write")
    assert out.startswith("WRITE 200"), out

    r = client.get("/dump")
    assert r.get_json() == {"shared": "v1", "peer": "from-other-process"}

    # The other process reads the shared committed state.
    out = run_peer(db_path, SECRET, token, "dump")
    assert "DUMP 200" in out
    assert '"shared":"v1"' in out.replace(" ", "") or "shared" in out

    # Another process revokes the id.
    out = run_peer(db_path, SECRET, token, "clear")
    assert out.startswith("CLEAR 200"), out

    rows = read_rows(db_path)
    revoked = {row[0]: row[3] for row in rows}
    assert revoked.get(old_sid) == 1

    # A brand-new app instance (process restart equivalent) with the same
    # database and secret still sees the revocation state on disk.
    restarted = make_app(db_path)
    restarted_client = restarted.test_client()
    restarted_client.set_cookie("session", token)
    r = restarted_client.get("/dump")
    assert r.get_json() == {}

    # And can create a new session after restart.
    r = restarted_client.get("/set/after/ok")
    assert r.status_code == 200
    new_token = cookie_token(r)
    assert decode_id(restarted, new_token) != old_sid


def test_conflict_exception_is_flask_sessions_attribute():
    import flask

    assert flask.sessions.SessionConflict is SessionConflict
    assert flask.SessionConflict is SessionConflict
