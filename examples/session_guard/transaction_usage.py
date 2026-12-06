"""SESSION_GUARD_DB 用法示例 —— 方式二：test_client().session_transaction()。

运行：

    python transaction_usage.py

脚本会在临时 SQLite 文件上演示：

1. 用 ``session_transaction`` 预置/写入会话；
2. 两个交错事务改同一个顶层键 -> 退出外层 ``with`` 时抛
   ``flask.sessions.SessionConflict``；
3. 不同顶层键的并发修改可以各自合并成功；
4. HTTP 视图写入遇到冲突时响应为 409、正文 ``Session conflict``、无 Cookie；
5. ``session.clear()`` 的撤销/换 ID 语义。

该脚本同时也是一份可执行的用法说明，所有断言通过即表示行为符合约定。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from flask import Flask
from flask import jsonify
from flask import session
from flask.sessions import SessionConflict


def build_app(db_path: str) -> Flask:
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="transaction-example-secret",
        SESSION_GUARD_DB=db_path,  # 必须是绝对路径字符串
    )

    @app.get("/dump")
    def dump():
        return jsonify(dict(session))

    @app.get("/conflict-view")
    def conflict_view():
        # 视图先写 k；随后直接把数据库里 k 的版本号 +1，模拟“打开后别的提交
        # 改过 k”。真实并发中这一步由另一个请求的提交完成。
        import json
        import sqlite3

        sid = session.guard_state["sid"]
        conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            versions = json.loads(
                conn.execute(
                    "SELECT versions FROM guard_session WHERE sid=?", (sid,)
                ).fetchone()[0]
            )
            versions["k"] = versions.get("k", 0) + 1
            conn.execute(
                "UPDATE guard_session SET versions=? WHERE sid=?",
                (json.dumps(versions), sid),
            )
        finally:
            conn.close()

        session["k"] = "view"
        return "ok"

    return app


def main() -> None:
    db_path = str(Path(tempfile.mkdtemp()) / "guard.db")
    app = build_app(db_path)
    client = app.test_client()

    # --- 写法二（1）：session_transaction 直接改写测试客户端会话 ----------
    # 退出 with 时才真正保存；新会话会生成随机 ID 并由客户端保存 Cookie。
    with client.session_transaction() as sess:
        sess["a"] = 1
        sess["b"] = 2
    print("seeded:", client.get("/dump").get_json())

    # --- 写法二（2）：交错事务改同一个键 -> 退出外层 with 时抛冲突 --------
    try:
        with client.session_transaction() as outer:
            with client.session_transaction() as inner:
                inner["a"] = 10  # 先提交，a 的版本前进
            outer["a"] = 11  # outer 仍基于打开时的快照
        raise AssertionError("expected SessionConflict")
    except SessionConflict as exc:
        print("transaction conflict raised on with-exit:", exc)

    # 获胜的 inner 提交保留；outer 整笔写入回滚。
    print("after conflict:", client.get("/dump").get_json())
    assert client.get("/dump").get_json() == {"a": 10, "b": 2}

    # --- 不同顶层键互不冲突，只合入各自变更的键 ---------------------------
    with client.session_transaction() as s1:
        with client.session_transaction() as s2:
            s2["b"] = 20
        s1["a"] = 100
    print("merged different keys:", client.get("/dump").get_json())
    assert client.get("/dump").get_json() == {"a": 100, "b": 20}

    # --- 写法一（HTTP）冲突：409 + 固定正文 + 不发会话 Cookie --------------
    # 先把 k 种入会话。
    with client.session_transaction() as sess:
        sess["k"] = 1
    resp = client.get("/conflict-view")
    print(
        "http conflict:",
        resp.status_code,
        resp.data,
        "set-cookie:",
        resp.headers.getlist("Set-Cookie"),
    )
    assert resp.status_code == 409
    assert resp.data == b"Session conflict"
    assert resp.headers.getlist("Set-Cookie") == []
    assert "Cookie" in resp.headers["Vary"]
    # 失败的写入没有覆盖已提交数据。
    assert client.get("/dump").get_json()["k"] == 1

    # --- clear()：撤销原 ID；空则删 Cookie，有数据则换新 ID ----------------
    with client.session_transaction() as sess:
        sess.clear()
    # transaction 内 clear 且无后续数据：保存时撤销 ID（这里不经过 HTTP 响应，
    # 客户端内部会收到删除 Cookie 的 Set-Cookie）。
    print("after clear:", client.get("/dump").get_json())
    assert client.get("/dump").get_json() == {}

    print("\nAll transaction-usage demonstrations passed.")


if __name__ == "__main__":
    main()
