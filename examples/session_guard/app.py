"""Flask SESSION_GUARD_DB example —— 方式一：HTTP 视图中的 session 写入。

运行：

    python app.py

然后：

    curl -c cookies.txt http://127.0.0.1:5000/set/name/alice
    curl -b cookies.txt http://127.0.0.1:5000/get
    curl -b cookies.txt http://127.0.0.1:5000/clear

要点：

* 只需设置 ``app.config["SESSION_GUARD_DB"]`` 为 SQLite 文件的**绝对路径**，
  默认会话接口即切换为带乐观锁的服务端会话；省略或设为 ``None`` 时仍是
  Flask 传统的签名 Cookie 会话。
* Cookie 里只有签名后的随机会话 ID（≥128 位随机量），不含业务数据。
* 同一会话的两个请求并发修改同一个顶层键时，后提交者保存时收到
  ``flask.sessions.SessionConflict``；在普通 HTTP 请求里它会被转成
  ``409 Session conflict``，且不发送会话 Cookie。
"""

from __future__ import annotations

import os
from pathlib import Path

from flask import Flask
from flask import jsonify
from flask import session

# 数据库文件放在本示例目录下；生产环境请改成持久化目录的绝对路径。
DEFAULT_DB = str(Path(__file__).resolve().parent / "session_guard.db")

app = Flask(__name__)

# 1) 必须设置 SECRET_KEY，否则打开会话时抛 ValueError。
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-secret-key-change-me")

# 2) 开启守卫会话：值必须是绝对路径字符串；文件不存在会自动创建。
#    设为 None 或删除这一行则恢复 Flask 默认的签名 Cookie 会话。
app.config["SESSION_GUARD_DB"] = os.environ.get("SESSION_GUARD_DB", DEFAULT_DB)

# 可选：沿用会话 Cookie 的名称与属性（默认值如下，通常无需修改）。
# app.config["SESSION_COOKIE_NAME"] = "session"
# app.config["SESSION_COOKIE_PATH"] = "/"
# app.config["SESSION_COOKIE_HTTPONLY"] = True
# app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


@app.get("/")
def index():
    return jsonify(
        {
            "usage": [
                "GET /set/<key>/<value>",
                "GET /get",
                "GET /clear",
            ],
            "session": dict(session),
        }
    )


@app.get("/set/<key>/<value>")
def set_value(key: str, value: str):
    # 普通写入：只合入与打开快照相比发生变化的顶层键。
    # 子对象原地修改（如 session["obj"]["x"] += 1）也会被识别为该顶层键变更。
    session[key] = value
    return jsonify({"ok": True, "set": {key: value}})


@app.get("/get")
def get_value():
    # 读取会设置 accessed，响应会沿用 Vary: Cookie。
    return jsonify(dict(session))


@app.get("/clear")
def clear_session():
    # clear() 保存时撤销原 ID：
    #   - 清空后没有数据 -> 撤销原 ID 并让浏览器删除原 Cookie；
    #   - 清空后又写入数据 -> 撤销原 ID，并把数据存到新 ID、签发新 Cookie。
    session.clear()
    return jsonify({"ok": True, "cleared": True})


@app.get("/nested")
def nested_mutation():
    session.setdefault("counter", {"n": 0})
    # 原地修改嵌套对象：顶层键 "counter" 的初末值按 Python 相等规则比较，
    # 能检测到这次变更并参与冲突判断与合并。
    session["counter"]["n"] += 1
    return jsonify(session["counter"])


if __name__ == "__main__":
    # 监听本机；多进程/多线程共享同一个 DB 文件与同一个 SECRET_KEY 即可
    # 共享提交与撤销结果，重启进程后仍然有效。
    app.run(host="127.0.0.1", port=5000, debug=False)
