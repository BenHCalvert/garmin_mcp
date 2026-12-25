"""The add-on launcher: its certificate step and the block on the home network."""

import json
import subprocess

import pytest

import addon_run


@pytest.fixture
def run(monkeypatch):
    """Replace the tailscale command with canned outcomes and record what was called."""
    calls, pauses, outcomes = [], [], []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        outcome = outcomes.pop(0)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        code, stderr = outcome
        return subprocess.CompletedProcess(cmd, code, stdout="PUBLIC CERT", stderr=stderr)

    monkeypatch.setattr(addon_run.subprocess, "run", fake_run)
    monkeypatch.setattr(addon_run.time, "sleep", pauses.append)
    return calls, pauses, outcomes


def test_first_try_works(run, capsys):
    calls, pauses, outcomes = run
    outcomes += [(0, "")]
    assert addon_run.get_certificate("garmin-mcp.example.ts.net", {"HOME": "/x"})
    cmd, kwargs = calls[0]
    assert cmd[-3:] == ["cert", "--cert-file=-", "garmin-mcp.example.ts.net"]
    assert cmd[: len(addon_run.as_user("tail"))] == addon_run.as_user("tail")
    assert kwargs["env"] == {"HOME": "/x"}
    assert pauses == []
    assert "PUBLIC CERT" not in capsys.readouterr().out


def test_retries_after_a_timeout_and_an_error(run, capsys):
    calls, pauses, outcomes = run
    outcomes += ["timeout", (1, "noise\nacme: Incorrect TXT record"), (0, "")]
    assert addon_run.get_certificate("h", {})
    assert len(calls) == 3
    assert pauses == [addon_run.CERT_PAUSE] * 2
    out = capsys.readouterr().out
    assert "timed out" in out and "Incorrect TXT record" in out


def test_gives_up_below_the_lets_encrypt_limit(run):
    calls, pauses, outcomes = run
    outcomes += [(1, "")] * 10
    assert not addon_run.get_certificate("h", {})
    assert len(calls) == addon_run.CERT_TRIES < 5
    assert len(pauses) == addon_run.CERT_TRIES - 1


def test_gateway_is_blocked_before_its_route_goes_in(monkeypatch):
    calls = []

    def fake_ip(*args, check=True):
        calls.append(args)
        routes = [{"dst": "default", "gateway": "172.30.32.1", "dev": "eth0"}, {"dst": "172.30.32.0/23", "dev": "eth0"}]
        out = "[]" if args[0] == "-6" else json.dumps(routes[:1] if args[-1] == "default" else routes)
        return subprocess.CompletedProcess(args, 0 if args[-1] == "1.1.1.1" or "get" not in args else 2, out, "")

    monkeypatch.setattr(addon_run, "ip", fake_ip)
    addon_run.fence_network()

    rules = [i for i, c in enumerate(calls) if c[1] == "rule"]
    route = calls.index(("-4", "route", "replace", "172.30.32.1/32", "dev", "eth0"))
    assert [c[7:-1] for c in (calls[i] for i in rules)] == [tuple(m) for m in addon_run.GATEWAY_BLOCKS]
    assert all(calls[i][-1] == "unreachable" for i in rules) and max(rules) < route


@pytest.mark.parametrize("reachable", ["tcp", "udp", "icmp", "1"])
def test_refuses_to_start_if_the_gateway_is_reachable(monkeypatch, reachable):
    def fake_ip(*args, check=True):
        routes = [{"dst": "default", "gateway": "172.30.32.1", "dev": "eth0"}]
        blocked = "get" in args and args[-1] != reachable
        return subprocess.CompletedProcess(args, 2 if blocked else 0, "[]" if args[0] == "-6" else json.dumps(routes), "")

    monkeypatch.setattr(addon_run, "ip", fake_ip)
    with pytest.raises(SystemExit, match="Couldn't block access"):
        addon_run.fence_network()
