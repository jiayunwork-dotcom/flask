"""Routing support for temporarily pausing registered blueprints.

Pausing a blueprint must make its rules behave as if they were never
registered, for both matching and URL building, without rebuilding the
registered rules or their custom URL converters.

The approach taken here is to build a lightweight filtered view of a
:class:`~werkzeug.routing.Map` for each frozen paused-name tuple. The
original :class:`~werkzeug.routing.Rule` objects are reused as-is (their
compiled parts and converter instances are shared); only the matcher state
tree and the endpoint-to-rules index are copied with the paused rules
removed. A standard :class:`~werkzeug.routing.MapAdapter` bound to that view
then implements all of Werkzeug's matching, redirect, ``Allow`` and building
semantics against exactly the surviving rules.
"""

from __future__ import annotations

import typing as t

from werkzeug.routing import Map
from werkzeug.routing import MapAdapter
from werkzeug.routing.matcher import State
from werkzeug.routing.matcher import StateMachineMatcher
from werkzeug.routing.rules import Rule

#: A frozen snapshot of the complete registered blueprint names that are
#: paused. Tuples are replaced wholesale by
#: :meth:`flask.Flask.set_paused_blueprints`, never mutated in place.
PausedBlueprints = tuple[str, ...]


def endpoint_is_paused(endpoint: t.Any, paused: PausedBlueprints) -> bool:
    """Check whether *endpoint* belongs to a paused blueprint registration.

    Endpoints created by a blueprint are prefixed with the blueprint's
    complete registered (dotted) name, for example ``"parent.child.view"``
    for the ``parent.child`` registration. Pausing ``"parent"`` therefore
    covers ``"parent.child"`` and every deeper nested registration through
    the dotted-name boundary.

    The same blueprint registered under several aliases uses a different
    complete name (and endpoint prefix) per alias, so each alias is judged
    independently.
    """
    if not isinstance(endpoint, str):
        return False

    for name in paused:
        if endpoint == name or endpoint.startswith(f"{name}."):
            return True

    return False


def rule_is_paused(rule: Rule, paused: PausedBlueprints) -> bool:
    """Check whether a registered *rule* is excluded by *paused*."""
    return endpoint_is_paused(rule.endpoint, paused)


def _filter_state(
    state: State,
    paused: PausedBlueprints,
    memo: dict[int, State],
) -> State:
    """Clone a matcher :class:`State`, dropping rules owned by paused bps.

    Transition structure (including the compiled :class:`RulePart` objects)
    is shared, while each state's ``rules`` list is filtered in the original
    order so rule priority at a shared terminal state is preserved.
    """
    cached = memo.get(id(state))

    if cached is not None:
        return cached

    filtered = State()
    memo[id(state)] = filtered

    filtered.rules = [rule for rule in state.rules if not rule_is_paused(rule, paused)]
    filtered.static = {
        key: _filter_state(child, paused, memo) for key, child in state.static.items()
    }
    filtered.dynamic = [
        (part, _filter_state(child, paused, memo)) for part, child in state.dynamic
    ]
    return filtered


def build_paused_map(source: Map, paused: PausedBlueprints) -> Map:
    """Build a routing map view containing only the unpaused rules.

    Rules are not added through :meth:`Map.add` (which would rebind and
    recompile them and reconstruct their converters); their already compiled
    state parts are reused directly.
    """
    view = Map(
        default_subdomain=source.default_subdomain,
        strict_slashes=source.strict_slashes,
        merge_slashes=source.merge_slashes,
        redirect_defaults=source.redirect_defaults,
        converters=source.converters,
        sort_parameters=source.sort_parameters,
        sort_key=source.sort_key,
        host_matching=source.host_matching,
    )

    root = _filter_state(source._matcher._root, paused, {})
    matcher = StateMachineMatcher(source._matcher.merge_slashes)
    matcher._root = root
    # Mirror Map.update() ordering for the cloned transition tree so
    # converter/part priority is identical to a fully initialized map even
    # if the source map has not been matched yet.
    matcher.update()
    view._matcher = matcher

    rules_by_endpoint: dict[t.Any, list[Rule]] = {}

    for endpoint, rules in source._rules_by_endpoint.items():
        surviving = [rule for rule in rules if not rule_is_paused(rule, paused)]

        if surviving:
            # Map.update sorts each endpoint's rules by build priority.
            surviving.sort(key=lambda rule: rule.build_compare_key())
            rules_by_endpoint[endpoint] = surviving

    view._rules_by_endpoint = rules_by_endpoint
    # The filtered tree and index are already ordered; mark the view as
    # remapped so MapAdapter.match/build do not rebuild anything.
    view._remap = False
    return view


def bind_paused_adapter(adapter: MapAdapter, view: Map) -> MapAdapter:
    """Create an adapter for *view* with the same binding as *adapter*.

    The binding arguments (host, script name, subdomain, scheme, path info
    and method) are copied from the adapter a request context already
    created, so matching behaves exactly like the normal adapter except that
    it only sees the rules in *view*.
    """
    return MapAdapter(
        view,
        server_name=adapter.server_name,
        script_name=adapter.script_name,
        subdomain=adapter.subdomain,
        url_scheme=adapter.url_scheme,
        path_info=adapter.path_info,
        default_method=adapter.default_method,
        query_args=adapter.query_args,
    )
