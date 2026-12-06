"""Tests for temporarily pausing registered blueprints.

Usage (pause for an isolation check, then resume)::

    # All routes and blueprints must be registered first.
    app.set_paused_blueprints(("admin", "internal.api"))

    # Requests now behave as if those registrations were never added:
    # their rules do not match, their endpoints cannot be built with
    # url_for, and nested blueprints are paused as well.

    ... run the isolation checks ...

    # Replace the whole list with an empty tuple to restore every route.
    app.set_paused_blueprints(())

Each call replaces the paused list atomically. The list is snapshotted by
every request context at creation, so an in-flight request (and a context
copied with ``copy_current_request_context``) keeps the list it started
with; contexts created after a call use the new list.
"""

from __future__ import annotations

import os
import threading

import pytest
from werkzeug.routing import BaseConverter
from werkzeug.routing import BuildError

import flask


def _nested_app(
    app: flask.Flask,
) -> tuple[flask.Blueprint, flask.Blueprint, flask.Blueprint]:
    """Build the parent/child/grandchild nesting used by the repo tests."""
    parent = flask.Blueprint("parent", __name__)
    child = flask.Blueprint("child", __name__)
    grandchild = flask.Blueprint("grandchild", __name__)

    @parent.route("/", endpoint="index")
    def parent_index():
        return "Parent yes"

    @parent.route("/no", endpoint="no")
    def parent_no():
        flask.abort(403)

    @child.route("/", endpoint="index")
    def child_index():
        return "Child yes"

    @child.route("/no", endpoint="no")
    def child_no():
        flask.abort(403)

    @grandchild.route("/", endpoint="index")
    def grandchild_index():
        return "Grandchild yes"

    @grandchild.route("/no", endpoint="no")
    def grandchild_no():
        flask.abort(403)

    child.register_blueprint(grandchild, url_prefix="/grandchild")
    parent.register_blueprint(child, url_prefix="/child")
    app.register_blueprint(parent, url_prefix="/parent")

    return parent, child, grandchild


def test_paused_list_starts_empty_and_setter_returns_none(app):
    assert app.paused_blueprints == ()
    assert app.set_paused_blueprints(()) is None
    assert app.paused_blueprints == ()


@pytest.mark.parametrize(
    "names",
    [
        ["parent"],  # must be a tuple, not a list
        ("parent", "missing"),  # unknown complete registered name
        (1,),  # items must be strings
        (None,),
        ("parent", "parent"),  # duplicates
        ("parent", "missing", "parent"),
    ],
)
def test_set_paused_blueprints_validation(app, names):
    bp = flask.Blueprint("parent", __name__)

    @bp.route("/")
    def index():
        return "ok"

    app.register_blueprint(bp)
    app.set_paused_blueprints(("parent",))

    with pytest.raises(ValueError):
        app.set_paused_blueprints(names)

    # The previous list remains in effect after a failed replacement.
    assert app.paused_blueprints == ("parent",)


def test_invalid_paused_list_does_not_change_routing(app, client):
    bp = flask.Blueprint("parent", __name__)

    @bp.route("/")
    def index():
        return "Parent yes"

    app.register_blueprint(bp)
    app.set_paused_blueprints(("parent",))
    assert client.get("/").status_code == 404

    with pytest.raises(ValueError):
        app.set_paused_blueprints(["parent"])

    # Still paused; the failed call did not restore the blueprint.
    assert client.get("/").status_code == 404

    app.set_paused_blueprints(())
    assert client.get("/").data == b"Parent yes"


def test_pause_and_resume_nested_blueprints(app, client):
    """Pausing a registered name pauses it and all nested children."""
    _nested_app(app)

    @app.route("/app-only")
    def app_only():
        return "App only"

    # Everything works before pausing.
    assert client.get("/parent/").data == b"Parent yes"
    assert client.get("/parent/child/").data == b"Child yes"
    assert client.get("/parent/child/grandchild/").data == b"Grandchild yes"
    assert client.get("/app-only").data == b"App only"

    # Pause the top-level registration: the whole subtree disappears.
    app.set_paused_blueprints(("parent",))
    assert app.paused_blueprints == ("parent",)

    assert client.get("/parent/").status_code == 404
    assert client.get("/parent/child/").status_code == 404
    assert client.get("/parent/child/grandchild/").status_code == 404
    # Routes outside the paused registration keep working.
    assert client.get("/app-only").data == b"App only"

    # Restore with an empty tuple; every nested route is available again.
    app.set_paused_blueprints(())
    assert app.paused_blueprints == ()

    assert client.get("/parent/").data == b"Parent yes"
    assert client.get("/parent/child/").data == b"Child yes"
    assert client.get("/parent/child/grandchild/").data == b"Grandchild yes"


def test_pause_a_nested_registration_only(app, client):
    _nested_app(app)

    # Pausing "parent.child" covers child and grandchild but not parent.
    app.set_paused_blueprints(("parent.child",))

    assert client.get("/parent/").data == b"Parent yes"
    assert client.get("/parent/child/").status_code == 404
    assert client.get("/parent/child/grandchild/").status_code == 404

    # Replacing the list with the deeper name narrows the pause scope.
    app.set_paused_blueprints(("parent.child.grandchild",))

    assert client.get("/parent/").data == b"Parent yes"
    assert client.get("/parent/child/").data == b"Child yes"
    assert client.get("/parent/child/grandchild/").status_code == 404

    app.set_paused_blueprints(())
    assert client.get("/parent/child/grandchild/").data == b"Grandchild yes"


def test_same_blueprint_aliases_are_judged_by_full_name(app, client):
    bp = flask.Blueprint("aliased", __name__)

    @bp.route("/x")
    def x():
        return "alias route"

    # The same blueprint object registered under two complete names.
    app.register_blueprint(bp, name="alias_a", url_prefix="/a")
    app.register_blueprint(bp, name="alias_b", url_prefix="/b")

    assert set(app.blueprints) >= {"alias_a", "alias_b"}
    assert client.get("/a/x").data == b"alias route"
    assert client.get("/b/x").data == b"alias route"

    # Pausing one alias does not pause the other registration.
    app.set_paused_blueprints(("alias_a",))
    assert client.get("/a/x").status_code == 404
    assert client.get("/b/x").data == b"alias route"

    # Pausing both aliases removes both registrations.
    app.set_paused_blueprints(("alias_a", "alias_b"))
    assert client.get("/a/x").status_code == 404
    assert client.get("/b/x").status_code == 404

    app.set_paused_blueprints(())
    assert client.get("/a/x").data == b"alias route"
    assert client.get("/b/x").data == b"alias route"


def test_paused_rule_is_skipped_when_another_rule_matches(app, client):
    # Register the blueprint rule for the same path first.
    bp = flask.Blueprint("shared_bp", __name__)

    @bp.route("/shared")
    def bp_shared():
        return "blueprint shared"

    app.register_blueprint(bp)

    @app.route("/shared")
    def app_shared():
        return "app shared"

    assert client.get("/shared").status_code == 200

    app.set_paused_blueprints(("shared_bp",))

    # The paused rule is treated as unregistered; the remaining app rule
    # handles the same path instead of producing a 404.
    response = client.get("/shared")
    assert response.status_code == 200
    assert response.data == b"app shared"

    app.set_paused_blueprints(())
    assert client.get("/shared").data == b"blueprint shared"


def test_paused_unique_path_returns_404(app, client):
    bp = flask.Blueprint("unique_bp", __name__)

    @bp.route("/only-bp")
    def bp_only():
        return "only bp"

    app.register_blueprint(bp)

    assert client.get("/only-bp").data == b"only bp"

    app.set_paused_blueprints(("unique_bp",))
    assert client.get("/only-bp").status_code == 404

    app.set_paused_blueprints(())
    assert client.get("/only-bp").data == b"only bp"


def test_405_and_options_allow_only_remaining_methods(app, client):
    # Same path, different method sets on two registrations. The blueprint
    # only accepts POST; the app rule only accepts GET (Flask adds HEAD and
    # automatic OPTIONS to its methods).
    bp = flask.Blueprint("method_bp", __name__)

    @bp.route("/methods", methods=["POST"])
    def bp_methods():
        return "bp post"

    app.register_blueprint(bp)

    @app.route("/methods")
    def app_methods():
        return "app get"

    # Before pausing, POST is handled by the blueprint rule and the
    # automatic OPTIONS Allow header aggregates both registrations.
    assert client.post("/methods").data == b"bp post"
    options = client.options("/methods")
    assert options.status_code == 200
    allow = {m.strip() for m in options.headers["Allow"].split(",")}
    assert {"GET", "HEAD", "POST", "OPTIONS"} <= allow

    app.set_paused_blueprints(("method_bp",))

    # GET still dispatches to the remaining app rule.
    assert client.get("/methods").data == b"app get"

    # POST no longer matches any remaining rule: 405 with an Allow header
    # containing only the remaining rule's methods.
    response = client.post("/methods")
    assert response.status_code == 405
    allow = {m.strip() for m in response.headers["Allow"].split(",")}
    assert "POST" not in allow
    assert {"GET", "HEAD", "OPTIONS"} <= allow

    # Automatic OPTIONS for the remaining rule reports only its methods.
    options = client.options("/methods")
    assert options.status_code == 200
    allow = {m.strip() for m in options.headers["Allow"].split(",")}
    assert "POST" not in allow
    assert {"GET", "HEAD", "OPTIONS"} <= allow

    app.set_paused_blueprints(())
    assert client.post("/methods").data == b"bp post"


def test_trailing_slash_redirect_uses_only_remaining_rules(app, client):
    bp = flask.Blueprint("slash_bp", __name__)

    @bp.route("/paused-slash/")
    def paused_slash():
        return "paused slash"

    app.register_blueprint(bp)

    @app.route("/kept-slash/")
    def kept_slash():
        return "kept slash"

    # The paused blueprint's branch rule normally redirects the no-slash
    # URL to the trailing-slash form.
    response = client.get("/paused-slash")
    assert response.status_code == 308
    assert response.headers["Location"].endswith("/paused-slash/")

    app.set_paused_blueprints(("slash_bp",))

    # With the branch rule paused there is no rule for the path at all, so
    # the trailing-slash redirect disappears and the result is 404.
    response = client.get("/paused-slash")
    assert response.status_code == 404
    assert "Location" not in response.headers

    # Redirects from remaining rules are unaffected.
    response = client.get("/kept-slash")
    assert response.status_code == 308
    assert response.headers["Location"].endswith("/kept-slash/")
    assert client.get("/kept-slash/").data == b"kept slash"

    app.set_paused_blueprints(())
    response = client.get("/paused-slash")
    assert response.status_code == 308


def test_default_value_redirect_uses_only_remaining_rules(app, client):
    bp = flask.Blueprint("defaults_bp", __name__)

    def entries(page):
        return f"entries {page}"

    # Two rules share one endpoint; the defaults rule is visited first and
    # redirects /entries/page/1 to the canonical /entries/.
    bp.add_url_rule(
        "/entries/", endpoint="entries", view_func=entries, defaults={"page": 1}
    )
    bp.add_url_rule("/entries/page/<int:page>", endpoint="entries", view_func=entries)
    app.register_blueprint(bp)

    response = client.get("/entries/page/1")
    assert response.status_code == 308
    assert response.headers["Location"].endswith("/entries/")

    app.set_paused_blueprints(("defaults_bp",))

    # Both rules of the endpoint belong to the paused registration, so the
    # default-value redirect (and the path) are gone.
    response = client.get("/entries/page/1")
    assert response.status_code == 404
    assert "Location" not in response.headers

    app.set_paused_blueprints(())
    response = client.get("/entries/page/1")
    assert response.status_code == 308
    assert response.headers["Location"].endswith("/entries/")


def test_request_context_keeps_snapshot_from_creation(app):
    bp = flask.Blueprint("snapshot_bp", __name__)

    @bp.route("/snapshot/", endpoint="index")
    def index():
        return "snapshot"

    app.register_blueprint(bp)

    # Context created while the list is empty keeps that list even if the
    # app list changes before url_for is called inside it.
    with app.test_request_context("/"):
        assert flask.url_for("snapshot_bp.index") == "/snapshot/"
        app.set_paused_blueprints(("snapshot_bp",))
        assert app.paused_blueprints == ("snapshot_bp",)
        assert flask.url_for("snapshot_bp.index") == "/snapshot/"

    # A context created after the switch uses the new list.
    with app.test_request_context("/"):
        with pytest.raises(BuildError):
            flask.url_for("snapshot_bp.index")

    app.set_paused_blueprints(())

    # A fresh context after resuming builds the URL again.
    with app.test_request_context("/"):
        assert flask.url_for("snapshot_bp.index") == "/snapshot/"


def test_copy_current_request_context_uses_original_snapshot(app):
    bp = flask.Blueprint("copy_bp", __name__)

    @bp.route("/copy/", endpoint="index")
    def index():
        return "copy"

    app.register_blueprint(bp)

    with app.test_request_context("/copy/"):

        @flask.copy_current_request_context
        def copied_work():
            return flask.url_for("copy_bp.index")

        # The copy is made from this context while the list is empty. The
        # switch happens afterwards but the copied context keeps the
        # original request's list.
        app.set_paused_blueprints(("copy_bp",))
        assert copied_work() == "/copy/"

    # A brand-new context sees the paused list.
    with app.test_request_context("/copy/"):
        with pytest.raises(BuildError):
            flask.url_for("copy_bp.index")

    app.set_paused_blueprints(())


def test_copy_current_request_context_thread_keeps_original_snapshot(app, client):
    worker_ready = threading.Event()
    release_worker = threading.Event()
    errors: list[BaseException] = []
    result: dict[str, object] = {}

    bp = flask.Blueprint("copy_thread_bp", __name__)

    @bp.route("/cp/", endpoint="index")
    def index():
        return "cp"

    @bp.route("/spawn", endpoint="spawn")
    def spawn():
        # The decorator creates the copied request context (with the
        # current empty snapshot) while this request is running.
        @flask.copy_current_request_context
        def work():
            worker_ready.set()
            release_worker.wait(10)
            try:
                result["url"] = flask.url_for("copy_thread_bp.index")
                result["ok"] = True
            except BuildError:
                result["ok"] = False
            return "work"

        worker = threading.Thread(target=work)
        worker.start()
        result["worker"] = worker
        return "spawned"

    app.register_blueprint(bp)

    drive_result: dict[str, int] = {}

    def drive_request():
        try:
            response = client.get("/spawn")
            drive_result["status"] = response.status_code
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    driver = threading.Thread(target=drive_request)
    driver.start()

    try:
        assert worker_ready.wait(10), "copied worker did not start"

        # Switch after the copy exists but while it is still running.
        app.set_paused_blueprints(("copy_thread_bp",))
        release_worker.set()
        driver.join(10)
        result["worker"].join(10)
    finally:
        release_worker.set()

    assert not driver.is_alive()
    assert not result["worker"].is_alive()
    assert errors == []
    assert drive_result.get("status") == 200
    # The copied context keeps the original request's empty snapshot and
    # can still build the now-paused endpoint's URL.
    assert result["ok"] is True
    assert result["url"] == "/cp/"

    app.set_paused_blueprints(())
    assert client.get("/cp/").data == b"cp"


def test_url_for_paused_endpoint_raises_build_error_directly(app):
    calls: list[tuple[str, str]] = []
    build_handler_calls: list[str] = []

    bp = flask.Blueprint("urlbp", __name__)

    @bp.url_defaults
    def blueprint_defaults(endpoint, values):
        calls.append(("blueprint", endpoint))
        values.setdefault("id", 1)

    @app.url_defaults
    def app_defaults(endpoint, values):
        calls.append(("app", endpoint))

    @bp.route("/urlbp/<int:id>", endpoint="show")
    def show(id):
        return f"show {id}"

    app.register_blueprint(bp)

    def build_error_handler(error, endpoint, values):
        build_handler_calls.append(endpoint)
        return "/handled/"

    app.url_build_error_handlers.append(build_error_handler)
    app.set_paused_blueprints(("urlbp",))

    with app.test_request_context("/"):
        # Relative endpoints are expanded first; the absolute form is used
        # here directly. Pausing the owning blueprint raises BuildError
        # without running URL defaults or build error handlers.
        with pytest.raises(BuildError):
            flask.url_for("urlbp.show", id=3)

    assert calls == []
    assert build_handler_calls == []

    # An unrelated unknown endpoint still goes through the normal build
    # error handling path.
    with app.test_request_context("/"):
        assert flask.url_for("missing.endpoint") == "/handled/"

    assert build_handler_calls == ["missing.endpoint"]
    assert ("app", "missing.endpoint") in calls

    app.set_paused_blueprints(())

    # The paused endpoint builds normally once resumed; its URL defaults
    # run as usual.
    with app.test_request_context("/"):
        assert flask.url_for("urlbp.show", id=3) == "/urlbp/3"


def test_relative_url_for_after_expansion_checks_pause(app, client):
    _nested_app(app)
    app.set_paused_blueprints(("parent.child",))

    # The request matches the still-active parent route; the request
    # context's snapshot is the paused list in effect at its creation.
    response = client.get("/parent/")
    assert response.status_code == 200

    with app.test_request_context("/parent/") as ctx:
        # Matching /parent/ resolved to the parent registration, so the
        # relative endpoint expands against the "parent" blueprint.
        assert ctx.request.blueprint == "parent"

        with pytest.raises(BuildError):
            flask.url_for(".child.index")

        # A relative endpoint staying inside the active parent builds.
        assert flask.url_for(".no") == "/parent/no"

    app.set_paused_blueprints(())


def test_app_url_for_uses_call_time_list_with_reused_app_context(app):
    app.config["SERVER_NAME"] = "localhost"

    bp = flask.Blueprint("outside_bp", __name__)

    @bp.route("/outside/", endpoint="index")
    def index():
        return "outside"

    app.register_blueprint(bp)

    # One long-lived application context is reused across the switch.
    with app.app_context():
        assert app.url_for("outside_bp.index") == "http://localhost/outside/"
        assert flask.url_for("outside_bp.index") == "http://localhost/outside/"

        app.set_paused_blueprints(("outside_bp",))

        # The list is evaluated at call time even though the app context's
        # adapter was created before the switch.
        with pytest.raises(BuildError):
            app.url_for("outside_bp.index")
        with pytest.raises(BuildError):
            flask.url_for("outside_bp.index")

        app.set_paused_blueprints(())
        assert app.url_for("outside_bp.index") == "http://localhost/outside/"


def test_pause_isolated_between_apps():
    app_one = flask.Flask("pause_app_one", root_path=os.path.dirname(__file__))
    app_two = flask.Flask("pause_app_two", root_path=os.path.dirname(__file__))

    bp_one = flask.Blueprint("shared_name", __name__)

    @bp_one.route("/x")
    def x_one():
        return "one"

    bp_two = flask.Blueprint("shared_name", __name__)

    @bp_two.route("/x")
    def x_two():
        return "two"

    app_one.register_blueprint(bp_one)
    app_two.register_blueprint(bp_two)

    client_one = app_one.test_client()
    client_two = app_two.test_client()

    assert client_one.get("/x").data == b"one"
    assert client_two.get("/x").data == b"two"

    app_one.set_paused_blueprints(("shared_name",))

    # Only app_one is affected.
    assert app_one.paused_blueprints == ("shared_name",)
    assert app_two.paused_blueprints == ()
    assert client_one.get("/x").status_code == 404
    assert client_two.get("/x").data == b"two"

    app_one.set_paused_blueprints(())
    assert client_one.get("/x").data == b"one"


def test_switch_does_not_rebuild_custom_converters(app, client):
    class CountingConverter(BaseConverter):
        instances: list[CountingConverter] = []

        def __init__(self, map, *args, **kwargs):
            super().__init__(map, *args, **kwargs)
            type(self).instances.append(self)

        def to_python(self, value):
            return value

        def to_url(self, value):
            return str(value)

    app.url_map.converters["count"] = CountingConverter

    bp = flask.Blueprint("converter_bp", __name__)

    @bp.route("/count/<count:value>", endpoint="count")
    def count_view(value):
        return value

    app.register_blueprint(bp)

    rule = next(
        rule
        for rule in app.url_map.iter_rules()
        if rule.endpoint == "converter_bp.count"
    )
    converter = rule._converters["value"]
    assert isinstance(converter, CountingConverter)
    instance_count_after_registration = len(CountingConverter.instances)

    # Toggle pause on and off repeatedly; filtered views reuse the rules and
    # their compiled converters instead of rebinding/recompiling them.
    app.set_paused_blueprints(("converter_bp",))
    assert client.get("/count/abc").status_code == 404
    app.set_paused_blueprints(())
    assert client.get("/count/abc").data == b"abc"
    app.set_paused_blueprints(("converter_bp",))
    assert client.get("/count/abc").status_code == 404
    app.set_paused_blueprints(())
    assert client.get("/count/abc").data == b"abc"

    assert rule._converters["value"] is converter
    assert len(CountingConverter.instances) == instance_count_after_registration

    # Building a URL through the request adapter keeps using the same
    # converter's to_url path.
    with app.test_request_context("/"):
        assert flask.url_for("converter_bp.count", value=42) == "/count/42"
    assert rule._converters["value"] is converter


def test_filtered_view_keeps_route_priority(app, client):
    # Overlapping dynamic patterns: the more specific int converter must
    # win for numeric values regardless of registration order, and the
    # filtered matcher performs the same transition sorting as the map.
    @app.route("/item/<int:item_id>", endpoint="item_int")
    def item_int(item_id):
        return f"int {item_id}"

    @app.route("/item/<name>", endpoint="item_str")
    def item_str(name):
        return f"str {name}"

    bp = flask.Blueprint("unrelated_bp", __name__)

    @bp.route("/unrelated")
    def unrelated():
        return "unrelated"

    app.register_blueprint(bp)

    # A non-empty pause list forces the request adapter onto a filtered
    # view; the overlapping app rules all survive.
    app.set_paused_blueprints(("unrelated_bp",))

    assert client.get("/item/42").data == b"int 42"
    assert client.get("/item/abc").data == b"str abc"
    assert client.get("/unrelated").status_code == 404

    app.set_paused_blueprints(())
    assert client.get("/item/42").data == b"int 42"


def test_active_custom_converter_works_through_filtered_view(app, client):
    class UpperConverter(BaseConverter):
        def to_python(self, value):
            return value.upper()

        def to_url(self, value):
            return str(value).lower()

    app.url_map.converters["upper"] = UpperConverter

    keep = flask.Blueprint("keep_bp", __name__)

    @keep.route("/u/<upper:word>", endpoint="u")
    def upper_view(word):
        return f"got {word}"

    gone = flask.Blueprint("gone_bp", __name__)

    @gone.route("/gone")
    def gone_view():
        return "gone"

    app.register_blueprint(keep)
    app.register_blueprint(gone)

    # Pausing an unrelated blueprint sends requests through a filtered view
    # while the custom-converter rule stays active and reuses its converter.
    app.set_paused_blueprints(("gone_bp",))

    response = client.get("/u/hello")
    assert response.status_code == 200
    assert response.data == b"got HELLO"
    assert client.get("/gone").status_code == 404

    with app.test_request_context("/"):
        assert flask.url_for("keep_bp.u", word="WORLD") == "/u/world"

    app.set_paused_blueprints(())
    assert client.get("/u/hello").data == b"got HELLO"


def test_switch_not_blocked_by_stuck_converter(app, client):
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    class SlowConverter(BaseConverter):
        def to_python(self, value):
            entered.set()
            release.wait(10)
            return value

        def to_url(self, value):
            return value

    app.url_map.converters["slow"] = SlowConverter

    bp = flask.Blueprint("slow_bp", __name__)

    @bp.route("/slow/<slow:value>", endpoint="slow")
    def slow_view(value):
        return f"slow {value}"

    @app.route("/plain", endpoint="plain")
    def plain():
        return "plain ok"

    app.register_blueprint(bp)

    result: dict[str, int] = {}

    def stuck_request():
        try:
            stuck_client = app.test_client()
            response = stuck_client.get("/slow/hello")
            result["status"] = response.status_code
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=stuck_request)
    thread.start()

    try:
        assert entered.wait(10), "slow converter was not entered"

        # Switching while another thread is blocked inside to_python must
        # return immediately and must not take any routing lock.
        app.set_paused_blueprints(("slow_bp",))

        # A request that does not depend on the stuck converter completes.
        response = client.get("/plain")
        assert response.status_code == 200
        assert response.data == b"plain ok"

        # New contexts use the new list: the paused converter route is gone.
        response = client.get("/slow/hello")
        assert response.status_code == 404
    finally:
        release.set()
        thread.join(10)

    assert not thread.is_alive()
    assert errors == []
    # The old request kept its creation-time (empty) snapshot and completes.
    assert result.get("status") == 200

    app.set_paused_blueprints(())


def test_switch_not_blocked_by_stuck_view(app, client):
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    bp = flask.Blueprint("toggle_bp", __name__)

    @bp.route("/toggle", endpoint="toggle")
    def toggle():
        return "toggle ok"

    @app.route("/stuck", endpoint="stuck")
    def stuck():
        entered.set()
        release.wait(10)
        return "stuck done"

    @app.route("/other", endpoint="other")
    def other():
        return "other ok"

    app.register_blueprint(bp)

    result: dict[str, int] = {}

    def stuck_request():
        try:
            stuck_client = app.test_client()
            response = stuck_client.get("/stuck")
            result["status"] = response.status_code
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    thread = threading.Thread(target=stuck_request)
    thread.start()

    try:
        assert entered.wait(10), "stuck view was not entered"

        app.set_paused_blueprints(("toggle_bp",))

        # Requests unrelated to the stuck view still complete.
        response = client.get("/other")
        assert response.status_code == 200
        assert response.data == b"other ok"

        # The paused blueprint route is unavailable to new requests.
        response = client.get("/toggle")
        assert response.status_code == 404
    finally:
        release.set()
        thread.join(10)

    assert not thread.is_alive()
    assert errors == []
    assert result.get("status") == 200

    app.set_paused_blueprints(())
