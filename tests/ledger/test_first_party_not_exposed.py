"""MCP exposes no run-event write path, and no public surface accepts first_party."""
import inspect
import re

from omem.integrations import mcp_server as ms


def test_mcp_server_has_no_run_event_or_first_party_surface():
    src = inspect.getsource(ms)
    assert not re.search(r"record_event|first_party|\.runs\b|RunOS|run_started|[\"'](audit|prov|trace)\.", src)


def test_mcp_tools_do_not_accept_first_party():
    for name, fn in vars(ms).items():
        target = getattr(fn, "fn", fn)
        if callable(target) and not name.startswith("_"):
            try:
                params = inspect.signature(target).parameters
            except (TypeError, ValueError):
                continue
            assert "first_party" not in params, name


def test_only_runos_internals_take_first_party():
    from omem.agent_state import AgentState
    from omem.state import RunOS

    assert "first_party" in inspect.signature(RunOS.record_event).parameters
    assert "first_party" not in inspect.signature(AgentState.record_event).parameters
