"""The dashboard only listens to its own page and to programs on this machine.

A page on any website can send requests to 127.0.0.1 from the visitor's browser.
Without a check, such a page could approve a plan, start the agent or run a
command for as long as `korgex serve` is running.
"""

import json

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from src import dashboard as D  # noqa: E402

LOCAL = "http://127.0.0.1:8090"
EVIL = "https://evil.example"


@pytest.fixture
def ran(monkeypatch):
    """Commands and prompts that got through. Nothing is really run."""
    got = []

    class Sandbox:
        def run(self, command, *a, **k):
            got.append(command)
            return {"exit_code": 1, "stdout": ""}

    class Agent:
        def __init__(self, *a, **k):
            pass

        def run_task(self, prompt):
            got.append(prompt)
            return {"success": True, "result": "", "iterations": 1}

    import src.agent
    import src.sandbox

    monkeypatch.setattr(src.sandbox.SandboxManager, "get", classmethod(lambda cls, *a, **k: Sandbox()))
    monkeypatch.setattr(src.agent, "KorgexAgent", Agent)
    monkeypatch.setattr(D, "_run_task_background", lambda description: got.append(description))
    monkeypatch.setitem(D._dashboard_state, "plan_approved", False)
    monkeypatch.setitem(D._dashboard_state, "logs", [])
    return got


@pytest.fixture
def local(ran, monkeypatch):
    monkeypatch.delenv("KORGEX_DASHBOARD_HOST", raising=False)
    return TestClient(D.create_app(), base_url=LOCAL)


POSTS = [
    ("/api/approve-plan", None),
    ("/api/send-feedback", {"feedback": "yes, go on"}),
    ("/api/new-task", {"description": "delete everything"}),
    ("/api/swarm/refactor", {"filepath": "src/cli.py"}),
    ("/api/swarm/heal", {"filepath": "x.py", "command": "touch owned"}),
    ("/api/swarm/profile", {"command": "python -c 'print(1)'"}),
]


def send(client, path, body, headers):
    # No content type, like a `no-cors` fetch with an untyped Blob: the browser sends it without asking first.
    return client.post(path, content=b"" if body is None else json.dumps(body).encode(), headers=headers)


@pytest.mark.parametrize("path,body", POSTS)
@pytest.mark.parametrize("headers", [
    {"origin": EVIL},
    {"origin": EVIL, "sec-fetch-site": "cross-site"},
    {"origin": "null"},                                 # a sandboxed iframe or a local file
    {"origin": "http://127.0.0.1:3000"},                # another server on this machine
    {"sec-fetch-site": "cross-site"},
    {"sec-fetch-site": "same-site"},
])
def test_other_websites_change_nothing(local, ran, path, body, headers):
    assert send(local, path, body, headers).status_code == 403
    assert ran == []
    assert D._dashboard_state["plan_approved"] is False


def test_other_websites_cannot_read_the_logs(local):
    D._dashboard_state["logs"].append({"type": "task", "message": "secret"})
    with pytest.raises(WebSocketDisconnect):
        with local.websocket_connect("/ws/logs", headers={"host": "127.0.0.1:8090", "origin": EVIL}) as ws:
            ws.send_text("logs")
            ws.receive_json()


@pytest.mark.parametrize("path", ["/", "/api/state", "/api/sandbox"])
@pytest.mark.parametrize("host", ["evil.example:8090", "evil.example", "127.0.0.1.evil.example:8090", ""])
def test_a_name_that_only_points_here_is_refused(local, path, host):
    """DNS rebinding: the browser thinks it's still on evil.example."""
    assert local.get(path, headers={"host": host}).status_code == 403


@pytest.mark.parametrize("base", [LOCAL, "http://localhost:8090", "http://LOCALHOST:8090"])
def test_its_own_page_still_works(ran, monkeypatch, base):
    monkeypatch.delenv("KORGEX_DASHBOARD_HOST", raising=False)
    client = TestClient(D.create_app(), base_url=base)
    own = {"origin": base.lower(), "sec-fetch-site": "same-origin"}
    assert client.get("/", headers={"sec-fetch-site": "none"}).status_code == 200
    assert client.get("/api/state", headers=own).status_code == 200
    assert client.post("/api/new-task", json={"description": "tidy up"}, headers=own).json()["status"] == "started"
    assert client.post("/api/approve-plan", headers=own).json() == {"status": "approved"}
    assert D._dashboard_state["plan_approved"] is True
    # The test client names itself "testserver" for WebSockets, whatever its base address.
    with client.websocket_connect("/ws/logs", headers={"host": base.lower().removeprefix("http://"), "origin": base.lower()}) as ws:
        ws.send_text("logs")
        assert ws.receive_json()[-1]["message"] == "New task: tidy up"


def test_ipv6_is_this_machine_too():
    # Not through the test client: older versions can't take such an address.
    own = {"host": "[::1]:8090", "origin": "http://[::1]:8090"}
    assert D.request_refusal(own, bound_host="::1", changes=True) is None
    assert D.request_refusal({**own, "origin": EVIL}, bound_host="::1", changes=True)
    assert D.request_refusal({"host": "[::2]:8090"}, bound_host="::1", changes=False)
    assert D.request_refusal({"host": "[broken"}, bound_host="::1", changes=False)


def test_programs_still_work(local, ran):
    """The VS Code sidecar and curl send no Origin."""
    assert local.post("/api/swarm/refactor", json={"filepath": "src/cli.py"}).json()["success"] is True
    assert local.post("/api/swarm/profile", json={"command": "python x.py"}).status_code == 200
    assert len(ran) == 2


def test_a_link_from_another_page_still_opens_it(local):
    assert local.get("/", headers={"sec-fetch-site": "cross-site"}).status_code == 200


def test_exposed_mode_takes_other_names_but_no_other_websites(ran):
    client = TestClient(D.create_app("0.0.0.0"), base_url="https://korgex.my-team.example")
    assert client.get("/api/state").status_code == 200
    assert client.post("/api/approve-plan", headers={"origin": "https://korgex.my-team.example"}).status_code == 200
    assert client.post("/api/approve-plan", headers={"origin": EVIL}).status_code == 403


def test_text_from_a_task_is_never_html():
    """`New task: <img onerror=…>` would run on the dashboard's own page and could press Approve."""
    script = D._DASHBOARD_HTML.split("<script>")[1]
    assert "innerHTML" not in script
