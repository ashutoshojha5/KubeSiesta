import pytest
from fastapi.testclient import TestClient

from app.main import USER_COOKIE, app


@pytest.fixture
def client():
    # Not used as a context manager, so the scheduler (lifespan) doesn't start
    return TestClient(app, base_url="https://testserver")


def test_first_visit_asks_for_name(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "What's your name?" in r.text
    assert 'action="/whoami"' in r.text
    assert "Node pools" not in r.text


def test_whitespace_cookie_counts_as_no_name(client):
    client.cookies.set(USER_COOKIE, "   ")
    assert "What's your name?" in client.get("/").text


def test_submitting_name_sets_cookie_and_shows_dashboard(client):
    r = client.post("/whoami", data={"name": "  Priya   Sharma "}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f'{USER_COOKIE}="Priya Sharma"') or cookie.startswith(f"{USER_COOKIE}=Priya")
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    page = client.get("/").text
    assert "Signed in as" in page and "Priya Sharma" in page and "Node pools" in page


@pytest.mark.parametrize("name", ["", "   "])
def test_empty_name_rejected(client, name):
    r = client.post("/whoami", data={"name": name}, follow_redirects=False)
    assert r.status_code == 400
    assert "Please enter your name." in r.text
    assert "set-cookie" not in r.headers


def test_name_is_escaped(client):
    client.post("/whoami", data={"name": "<script>x</script>"})
    page = client.get("/").text
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page


def test_change_name_clears_cookie(client):
    client.post("/whoami", data={"name": "Priya"})
    r = client.post("/forget-name", follow_redirects=False)
    assert r.status_code == 303
    assert USER_COOKIE not in client.cookies
    assert "What's your name?" in client.get("/").text


def test_actions_require_name(client):
    r = client.post("/namespaces/dev1/sleep")
    assert r.status_code == 400 and "Set your name first" in r.text


def test_config_page_shows_current_settings(client):
    r = client.get("/config")
    assert r.status_code == 200
    assert "SIESTA_MANAGED_NAMESPACES" in r.text and "SIESTA_AKS_CLUSTER_NAME" in r.text
    assert "SIESTA_AWS_REGION" not in r.text  # other provider's settings are hidden
    assert "Off hours" in r.text


def test_config_link_on_dashboard_and_json(client):
    client.cookies.set(USER_COOKIE, "Priya")
    assert 'href="/config"' in client.get("/").text
    assert client.get("/api/config").json()["provider"] == "aks"


def test_every_setting_has_help():
    from app.config import Settings
    from app.config_help import HELP
    assert set(Settings.model_fields) <= set(HELP)


def test_config_page_has_info_button_and_help_per_setting(client):
    page = client.get("/config").text
    assert 'aria-label="About SIESTA_LEASE_HOURS"' in page
    assert "How long a namespace woken during off hours stays up" in page


def test_config_page_links_to_where_settings_are_edited(client, monkeypatch):
    from app.config import get_settings
    assert "To change any of these settings" not in client.get("/config").text  # not set in tests
    monkeypatch.setenv("SIESTA_CONFIG_URL", "https://example.test/configmap.yaml")
    get_settings.cache_clear()
    try:
        assert 'href="https://example.test/configmap.yaml"' in client.get("/config").text
    finally:
        get_settings.cache_clear()


def test_namespaces_show_argocd_column(client, monkeypatch):
    from app.config import get_settings
    from app.deps import get_scaler
    from app.kube import ArgoApp
    from app.scaler import Scaler
    from app.state import State
    from test_scaler import FakeKube, FakePools, wl

    monkeypatch.setenv("SIESTA_FLUX_ENABLED", "false")
    monkeypatch.setenv("SIESTA_ARGOCD_ENABLED", "true")
    get_settings.cache_clear()
    settings = get_settings()
    kube = FakeKube([wl("dev1", "api", 2), wl("dev2", "api", 1)])
    kube.argocd = {"dev1": ("dev1", ArgoApp("argocd", "dev1", {"selfHeal": True}, None))}
    app.dependency_overrides[get_scaler] = lambda: Scaler(kube, FakePools([]), State(settings), settings)
    try:
        page = client.get("/partials/namespaces").text
        assert "<th>Argo CD</th>" in page and "<th>Flux</th>" not in page
        assert page.count("not isolated") == 1  # dev2 has no labelled Application
        detail = client.get("/partials/namespaces/dev1").text
        assert "pauses Argo CD auto-sync" in detail
        assert client.get("/api/namespaces").json()[0]["argocd_isolated"] is True
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


@pytest.fixture
def off_hours(client, monkeypatch):
    """Off hours, dev1 asleep, userpool at 0 with 3 nodes saved for the morning."""
    from app.config import Settings, get_settings
    from app.deps import get_scaler
    from app.nodepools import NodePool
    from app.scaler import Scaler
    from app.state import State
    from test_scaler import FakeKube, FakePools, wl

    monkeypatch.setattr(Settings, "in_off_window", lambda self, when=None: True)
    monkeypatch.setenv("SIESTA_FLUX_ENABLED", "false")
    get_settings.cache_clear()
    settings = get_settings()
    kube = FakeKube([wl("dev1", "api", 2)])
    pools = FakePools([NodePool("systempool", "System", "D2", 1, False, "Succeeded", False),
                       NodePool("userpool", "User", "D4", 0, False, "Succeeded", False)])
    scaler = Scaler(kube, pools, State(settings), settings)
    scaler.sleep_namespace("dev1", "schedule")
    scaler.state.save_pool_count("userpool", 3, overwrite=True)
    app.dependency_overrides[get_scaler] = lambda: scaler
    client.post("/whoami", data={"name": "Priya"})
    yield client, kube, pools
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def test_off_hours_wake_opens_node_pop_up(off_hours):
    client, _, _ = off_hours
    assert 'hx-get="/namespaces/dev1/wake-form"' in client.get("/partials/namespaces").text
    form = client.get("/namespaces/dev1/wake-form").text
    assert "<dialog" in form and 'value="userpool"' in form and 'value="systempool"' not in form
    assert 'value="1" min="0" max="3"' in form  # suggested 1 node, at most the 3 saved


def test_off_hours_wake_scales_only_the_chosen_nodes(off_hours):
    client, kube, pools = off_hours
    r = client.post("/namespaces/dev1/wake", data={"pool": ["userpool"], "count": ["2"]})
    assert r.status_code == 200 and "wake dev1 (userpool 2)" in r.text
    assert pools.calls == [("userpool", 2, True)]
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2


@pytest.mark.parametrize("data", [{"pool": ["userpool"], "count": ["4"]}, {"pool": ["systempool"], "count": ["2"]},
                                  {"pool": ["userpool", "userpool"], "count": ["1"]}])
def test_off_hours_wake_rejects_bad_node_counts(off_hours, data):
    client, kube, pools = off_hours
    assert client.post("/namespaces/dev1/wake", data=data).status_code == 400
    assert pools.calls == [] and kube.workloads[("dev1", "Deployment", "api")].replicas == 0


def test_working_hours_wake_needs_no_pop_up(client, monkeypatch):
    from app.config import Settings, get_settings
    from app.deps import get_scaler
    from app.scaler import Scaler
    from app.state import State
    from test_scaler import FakeKube, FakePools, wl

    monkeypatch.setattr(Settings, "in_off_window", lambda self, when=None: False)
    monkeypatch.setenv("SIESTA_FLUX_ENABLED", "false")
    get_settings.cache_clear()
    settings = get_settings()
    kube = FakeKube([wl("dev1", "api", 2)])
    scaler = Scaler(kube, FakePools([]), State(settings), settings)
    scaler.sleep_namespace("dev1", "a")
    app.dependency_overrides[get_scaler] = lambda: scaler
    try:
        page = client.get("/partials/namespaces").text
        assert 'hx-post="/namespaces/dev1/wake"' in page and "wake-form" not in page
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def test_off_hours_hides_and_refuses_single_workload_scaling(off_hours):
    client, kube, pools = off_hours
    detail = client.get("/partials/namespaces/dev1").text
    assert "/workloads/" not in detail and "disabled during off hours" in detail
    r = client.post("/namespaces/dev1/workloads/Deployment/api/scale", data={"replicas": "1"})
    assert r.status_code == 403 and kube.workloads[("dev1", "Deployment", "api")].replicas == 0
    assert client.post("/nodepools/userpool/scale", data={"count": "1"}).status_code == 200  # pools still allowed
    assert pools.calls == [("userpool", 1, True)]


# --- manual wake ------------------------------------------------------------

def test_config_shows_manual_wake_settings(client):
    page = client.get("/config").text
    for name in ("SIESTA_MANUAL_WAKE_NAMESPACES", "SIESTA_MANUAL_WAKE_NODEPOOLS"):
        assert f'aria-label="About {name}"' in page
    assert "stay asleep until someone wakes them" in page and "stay at their off-hours size" in page
    config = client.get("/api/config").json()
    assert config["manual_wake_namespaces"] == [] and config["manual_wake_nodepools"] == []


@pytest.fixture
def scaler_override(monkeypatch):
    """Installs a scaler built from fakes, with Flux off; returns a function taking (workloads, pools)."""
    from app.config import get_settings
    from app.deps import get_scaler
    from app.scaler import Scaler
    from app.state import State
    from test_scaler import FakeKube, FakePools

    monkeypatch.setenv("SIESTA_FLUX_ENABLED", "false")

    def install(workloads, pools, namespaces=None):
        get_settings.cache_clear()
        settings = get_settings()
        kube = FakeKube(workloads, namespaces=namespaces)
        fake_pools = FakePools(pools)
        scaler = Scaler(kube, fake_pools, State(settings), settings)
        app.dependency_overrides[get_scaler] = lambda: scaler
        return scaler, kube, fake_pools

    yield install
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def test_namespaces_mark_manual_wake(client, monkeypatch, scaler_override):
    from test_scaler import wl
    monkeypatch.setenv("SIESTA_MANUAL_WAKE_NAMESPACES", '["dev1", "other"]')
    scaler_override([wl("dev1", "api", 1), wl("dev2", "api", 1), wl("other", "api", 1)], [])
    page = client.get("/partials/namespaces?show_all=true").text
    assert "other" in page  # listed, but not managed, so no badge
    assert page.count("· manual wake") == 1
    dev1_row = page.split('hx-target="#detail-dev1"')[1].split("</td>")[0]
    assert "· manual wake" in dev1_row
    api = {n["name"]: n for n in client.get("/api/namespaces").json()}
    assert api["dev1"]["manual_wake"] is True and api["dev2"]["manual_wake"] is False


def test_nodepools_mark_manual_wake(client, monkeypatch, scaler_override):
    from app.nodepools import NodePool
    monkeypatch.setenv("SIESTA_MANUAL_WAKE_NODEPOOLS", '["*"]')
    scaler_override([], [NodePool("systempool", "System", "D2", 1, False, "Succeeded", False),
                         NodePool("userpool", "User", "D4", 2, False, "Succeeded", False),
                         NodePool("lockedpool", "User", "D4", 2, False, "Succeeded", True),
                         NodePool("autopool", "User", "D4", 2, True, "Succeeded", False)])
    page = client.get("/partials/nodepools").text
    assert page.count("· manual wake") == 2  # systempool and userpool; not protected or autoscaled pools
    assert "<td>userpool <span" in page and "<td>lockedpool</td>" in page and "<td>autopool</td>" in page


def test_working_hours_wake_with_pools_down_opens_node_pop_up(client, monkeypatch, scaler_override):
    from app.config import Settings
    from app.nodepools import NodePool
    from test_scaler import wl
    monkeypatch.setattr(Settings, "in_off_window", lambda self, when=None: False)
    monkeypatch.setenv("SIESTA_MANUAL_WAKE_NODEPOOLS", '["userpool"]')
    scaler, kube, pools = scaler_override(
        [wl("dev1", "api", 2)],
        [NodePool("systempool", "System", "D2", 1, False, "Succeeded", False),
         NodePool("userpool", "User", "D4", 0, False, "Succeeded", False),
         NodePool("otherpool", "User", "D4", 0, False, "Succeeded", False)])
    scaler.sleep_namespace("dev1", "schedule")
    scaler.state.save_pool_count("userpool", 3, overwrite=True)
    client.post("/whoami", data={"name": "Priya"})

    assert 'hx-get="/namespaces/dev1/wake-form"' in client.get("/partials/namespaces").text
    form = client.get("/namespaces/dev1/wake-form").text
    assert "It's off hours" not in form and "User node pools are scaled down" in form
    assert 'value="userpool"' in form and 'value="systempool"' not in form

    r = client.post("/namespaces/dev1/wake", data={"pool": ["userpool"], "count": ["2"]})
    assert r.status_code == 200
    assert pools.calls == [("userpool", 2, True)]  # otherpool left at 0
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert scaler.state.leases() == {}


# --- live workload lists ----------------------------------------------------

@pytest.fixture
def live(client, monkeypatch):
    from app.config import get_settings
    from app.deps import get_scaler
    from app.scaler import Scaler
    from app.state import State
    from test_scaler import FakeKube, FakePools, wl

    monkeypatch.setenv("SIESTA_FLUX_ENABLED", "false")
    get_settings.cache_clear()
    settings = get_settings()
    kube = FakeKube([wl("dev1", "api", 2)])
    app.dependency_overrides[get_scaler] = lambda: Scaler(kube, FakePools([]), State(settings), settings)
    yield client, kube
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def test_partials_are_not_cached(live):
    client, _ = live
    for path in ("/partials/namespaces", "/partials/namespaces/dev1", "/partials/nodepools", "/partials/activity"):
        assert client.get(path).headers["cache-control"] == "no-store", path
    assert "no-store" not in client.get("/config").headers.get("cache-control", "")


def test_workload_list_reflects_cluster_on_every_request(live):
    from test_scaler import wl

    client, kube = live
    first = client.get("/partials/namespaces/dev1").text
    assert "api" in first and "worker" not in first

    kube.workloads[("dev1", "StatefulSet", "db")] = wl("dev1", "db", 1, kind="StatefulSet")
    kube.workloads[("dev1", "Deployment", "worker")] = wl("dev1", "worker", 3)
    second = client.get("/partials/namespaces/dev1").text
    assert "db" in second and "StatefulSet" in second and "worker" in second

    del kube.workloads[("dev1", "Deployment", "api")]
    del kube.workloads[("dev1", "StatefulSet", "db")]
    third = client.get("/partials/namespaces/dev1").text
    assert "worker" in third and "<td>api</td>" not in third and "<td>db</td>" not in third

    kube.workloads.clear()
    assert "No Deployments or StatefulSets" in client.get("/partials/namespaces/dev1").text


def test_namespace_table_polls_and_links_are_toggle_hooks(live):
    client, _ = live
    client.cookies.set(USER_COOKIE, "Priya")
    page = client.get("/").text
    assert "every 10s [!document.querySelector('#namespaces input:focus')]" in page
    assert "openDetails" in page
    assert 'data-ns-toggle="dev1"' in client.get("/partials/namespaces?show_all=true").text


def test_open_workload_panel_polls_and_has_refresh_button(live):
    client, _ = live
    detail = client.get("/partials/namespaces/dev1").text
    assert "every 10s [!document.querySelector('#detail-dev1 input:focus')]" in detail
    assert 'hx-get="/partials/namespaces/dev1"' in detail and 'hx-target="#detail-dev1"' in detail
    assert ">Refresh</button>" in detail


def test_index_formats_html_errors_and_clears_transient_ones(client):
    client.cookies.set(USER_COOKIE, "Priya")
    page = client.get("/").text
    assert "`HTTP ${xhr.status}" in page and '"Network error"' in page
    assert "/<html/i.test(msg)" in page
    assert 'div.dataset.transient = "true"' in page
    assert 'addEventListener("htmx:afterRequest"' in page
    assert "e.detail.successful" in page
    assert """querySelector('[data-transient="true"]')""" in page
