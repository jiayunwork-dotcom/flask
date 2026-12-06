# SESSION_GUARD_DB：带乐观并发保护的 Flask 服务端会话

为 Flask 默认会话增加一个 SQLite 支撑的守卫会话接口。设置
`app.config["SESSION_GUARD_DB"]` 后，默认会话从“Cookie 里放全部数据的签名
Cookie 会话”切换为“Cookie 只带签名会话 ID、数据存 SQLite、按顶层键做乐观
并发控制”的会话；不配置或设为 `None` 时行为与 Flask 原生完全一致。

实现位于：

- `src/flask/session_guard.py`：`GuardSessionInterface` / `GuardSession`
- `src/flask/sessions.py`：`flask.sessions.SessionConflict` 与默认接口的配置委派
- `src/flask/app.py`：冲突统一映射为 HTTP `409 Session conflict`，新增默认配置项

## 1. 配置

```python
from flask import Flask

app = Flask(__name__)

# 必须设置 SECRET_KEY（或 app.secret_key），否则打开会话时抛 ValueError。
app.config["SECRET_KEY"] = "change-me-to-a-long-random-secret"

# PATH 必须是 SQLite 文件的【绝对路径字符串】；文件不存在会自动创建，
# 父目录也会自动创建。可以是 /var/lib/myapp/session.db 或
# /tmp/myapp/session.db（测试里常用 str(tmp_path / "sessions.db")）。
app.config["SESSION_GUARD_DB"] = "/var/lib/myapp/session_guard.db"
```

校验规则（都在**打开会话时**触发 `ValueError`）：

- `SESSION_GUARD_DB` 不是非空 `str`、不是绝对路径（例如相对路径、
  `pathlib.Path`、`bytes`、整数、空串）；
- 没有设置 `SECRET_KEY`（为空或 `None`）。

省略 `SESSION_GUARD_DB` 或显式设为 `None`：走 Flask 原来的签名 Cookie
会话，不受任何影响。

Cookie 的名称和所有属性（`SESSION_COOKIE_NAME`、`SESSION_COOKIE_PATH`、
`SESSION_COOKIE_DOMAIN`、`SESSION_COOKIE_HTTPONLY`、
`SESSION_COOKIE_SECURE`、`SESSION_COOKIE_SAMESITE`、
`SESSION_COOKIE_PARTITIONED`）与原生会话完全共用。

## 2. 两种写入用法

### 方式一：HTTP 视图里写 `session`（生产路径）

```python
from flask import session

@app.route("/login", methods=["POST"])
def login():
    session["user_id"] = 42          # 普通写入
    session["profile"] = {"name": "Ada"}
    return "ok"

@app.route("/profile")
def profile():
    return dict(session)              # 打开时读取该 ID 的数据快照
```

- 首次保存非空新会话时，生成 **256 位随机量**（`secrets.token_hex(32)`，
  高于要求的 128 位）的 ID，用 `SECRET_KEY` 签名后通过 `Set-Cookie` 下发；
  Cookie 里只有这个签名 ID，没有业务数据。
- 之后更新**已有 ID** 不再重发 Cookie；删除/清空时用同名同属性下发过期
  Cookie。
- `after_request` 里对 `session` 的修改同样会被保存（保存发生在所有
  `after_request` 之后）。

**冲突时的 HTTP 行为**：本次请求改过的某个顶层键，若在打开快照之后被别的
提交改过（即使对方后来又改回原值，版本号仍单调前进），整笔写入冲突：

```text
HTTP/1.1 409 CONFLICT
Content-Type: text/html; charset=utf-8
Vary: Cookie

Session conflict
```

响应**不携带任何会话 `Set-Cookie`**。`Vary: Cookie` 照旧在会话被访问时
添加。

保存永久会话（`session.permanent = True` 或写入 `_permanent`）会抛
`ValueError`（守卫 ID Cookie 一律是浏览器会话 Cookie）。

可运行示例：[`app.py`](app.py)。

### 方式二：`app.test_client().session_transaction()`（测试/脚本路径）

```python
with app.test_client().session_transaction() as sess:
    sess["user_id"] = 42
    sess["profile"] = {"name": "Ada"}
# 退出 with 时保存；新 ID 的 Cookie 由测试客户端的 cookie jar 保存
```

判断规则与 HTTP 路径完全相同；区别只是冲突不经过 HTTP 错误映射，而是在
**退出 `with` 时**抛出 `flask.sessions.SessionConflict`：

```python
import pytest
from flask.sessions import SessionConflict

with pytest.raises(SessionConflict):
    with client.session_transaction() as outer:
        # 另一个事务先提交了同一个键
        with client.session_transaction() as inner:
            inner["user_id"] = 7
        outer["user_id"] = 99   # 基于旧快照 -> 退出 outer 时冲突
```

注意：Werkzeug 3 的测试客户端中，直接传 `headers={"Cookie": ...}` 会被
客户端 cookie jar 覆盖；要手工指定 Cookie 请用
`client.set_cookie("session", token)`，或直接用 `session_transaction()` /
普通请求让 jar 自动维护。

可运行、自带断言的示例：[`transaction_usage.py`](transaction_usage.py)
（`python transaction_usage.py`）。

## 3. 保存与冲突语义（契约摘要）

- 打开会话时读取该签名 ID 对应的**数据快照**与每个顶层键的单调版本号；
  缺 Cookie、验签失败、ID 不存在或已撤销，都从空会话开始。
- 保存时按 **Python 相等规则**比较初末映射，找出新增/删除/变值的顶层键；
  嵌套对象原地修改（如 `session["obj"]["x"] += 1`）因快照做了深拷贝而会
  被识别为该顶层键变更。
- 普通写入只把这些键合并回数据库当前映射（别人新增/修改的其它键保留），
  并把本次涉及键的版本号 +1。
- 本次变更键中只要有一个键的当前版本与打开时不一致，整笔写入回滚并冲突。
- 删掉最后一个键（映射变空）**仍保留原 ID**，不会撤销、不发删除 Cookie。
- 没有任何变更且没有调用 `session.clear()` 时，不写数据库、不动 Cookie。
- 调用 `session.clear()` 后，保存时撤销原 ID（置 `revoked`），即使会话已
  空、或期间已有普通写入先提交：
  - 清空后又留有数据：撤销原 ID，并把数据保存到**新 ID**、签发新 Cookie；
  - 清空后为空：提交撤销并按原 Cookie 名称/属性删除 Cookie。
- 打开时存在的 ID 若已被别的提交撤销，则该请求的普通写入或 `clear()`
  都抛 `SessionConflict`（HTTP 为 409）。
- 数据库连接只在打开读快照和保存提交的短事务期间持有；视图执行期间不持有
  任何锁，因此一个视图卡住时，同会话的其他请求仍可提交。
- 所有提交都在 SQLite `BEGIN IMMEDIATE` 事务内完成并带 `busy_timeout`，
  多线程/多进程安全；同一数据库文件、同一 `SECRET_KEY` 的多个进程共享
  提交与撤销结果，重启进程后仍然有效。`SECRET_KEY_FALLBACKS` 中的旧密钥
  也可用于验签旧 ID。

## 4. 测试

仓库自带的规格测试（37 个用例，含跨进程子进程与线程并发场景）：

```bash
python -m pytest tests/test_session_guard.py -q
```

两个示例脚本：

```bash
python examples/session_guard/transaction_usage.py
python examples/session_guard/app.py          # 然后 curl 演练
```
