import json
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.kube import ArgoApp, FluxObject, KedaObject, Workload
from app.nodepools import NodePool
from app.scaler import Scaler
from app.state import State

IST = ZoneInfo("Asia/Kolkata")


# --- fakes ------------------------------------------------------------------

class FakeKube:
    def __init__(self, workloads, flux=(), namespaces=None):
        self.workloads = {(w.namespace, w.kind, w.name): w for w in workloads}
        self.flux = {(f.kind, f.name): f for f in flux}
        self.namespaces = namespaces or sorted({w.namespace for w in workloads})
        self.cronjobs_suspended: set[str] = set()
        self.keda: dict[str, KedaObject] = {}
        self.argocd: dict[str, tuple[str, ArgoApp]] = {}  # name -> (namespace it is labelled for, app)
        self.argocd_calls: list[tuple[str, str]] = []
        self.events: list[tuple] = []  # wake/sleep calls in order, to check the wake sequence
        self.slow: set[str] = set()    # workloads that only become ready after the next poll (tick)
        self.stuck: set[str] = set()   # workloads that never become ready

    def list_namespaces(self):
        return self.namespaces

    def list_workloads(self, ns):
        return [Workload(**vars(w)) for w in self.workloads.values() if w.namespace == ns]

    def scale_workload(self, w, replicas, original="keep"):
        stored = self.workloads[(w.namespace, w.kind, w.name)]
        stored.replicas = replicas
        stored.ready = 0 if w.name in self.slow | self.stuck else replicas
        if original != "keep":
            stored.original_replicas = original
        self.events.append(("scale", w.kind, f"{w.namespace}/{w.name}", replicas))

    def tick(self, _seconds=None):
        """Stands in for time passing while the scaler waits: slow workloads become ready."""
        self.events.append(("wait",))
        for w in self.workloads.values():
            if w.name in self.slow:
                w.ready = w.replicas

    def suspend_cronjobs(self, ns):
        self.cronjobs_suspended.add(ns)

    def resume_cronjobs(self, ns):
        self.cronjobs_suspended.discard(ns)
        self.events.append(("resume-cronjobs", ns))

    def keda_objects(self, ns):
        return [KedaObject(**vars(k)) for k in self.keda.values() if k.namespace == ns]

    def set_keda_paused(self, obj, paused):
        k = self.keda[obj.name]
        k.paused = k.paused_by_us = paused

    def argocd_apps(self, ns):
        return [ArgoApp(**vars(a)) for owner, a in self.argocd.values() if owner == ns]

    def pause_argocd_app(self, app):
        stored = self.argocd[app.name][1]
        stored.saved = app.saved if app.saved is not None else json.dumps(app.automated)
        stored.automated = None
        self.argocd_calls.append(("pause", app.name))

    def resume_argocd_app(self, app):
        stored = self.argocd[app.name][1]
        stored.automated, stored.saved = json.loads(app.saved), None
        self.argocd_calls.append(("resume", app.name))

    def flux_objects(self, ns, flux_ns):
        return [FluxObject(**vars(f)) for f in self.flux.values() if ns in (f.namespace, f.name.removeprefix("apps-"))]

    def set_flux_suspended(self, obj, suspend):
        f = self.flux[(obj.kind, obj.name)]
        f.suspended = suspend
        f.suspended_by_us = suspend
        if not suspend:
            self.events.append(("resume-flux", obj.name))


class FakePools:
    def __init__(self, pools):
        self.pools = {p.name: p for p in pools}
        self.calls = []  # (name, count, wait)

    def list(self):
        return list(self.pools.values())

    def get(self, name):
        return self.pools[name]

    def scale(self, name, count, wait=True):
        self.calls.append((name, count, wait))
        self.pools[name].count = count


class FixedClockSettings(Settings):
    fixed_now: datetime = datetime(2026, 10, 21, 12, 0, tzinfo=IST)  # Wednesday

    def now(self):
        return self.fixed_now


def wl(ns, name, replicas, kind="Deployment"):
    return Workload(kind=kind, namespace=ns, name=name, replicas=replicas, ready=replicas, original_replicas=None)


@pytest.fixture
def setup():
    settings = FixedClockSettings()
    kube = FakeKube(
        [wl("dev1", "api", 2), wl("dev1", "mongo", 1, "StatefulSet"), wl("dev1", "idle", 0),
         wl("monitoring", "grafana", 1), wl("kube-system", "coredns", 2)],
        flux=[
            FluxObject("Kustomization", "flux-system", "apps-dev1", False, False),
            FluxObject("HelmRelease", "dev1", "api", False, False),
            FluxObject("Kustomization", "flux-system", "monitoring", False, False),
        ],
    )
    pools = FakePools([
        NodePool("systempool", "System", "D2", 4, False, "Succeeded", False),
        NodePool("userpool", "User", "D4", 3, False, "Succeeded", False),
    ])
    scaler = Scaler(kube, pools, State(settings), settings)
    scaler._sleep = kube.tick  # waiting for readiness takes no real time
    return settings, kube, pools, scaler


# --- tests --------------------------------------------------------------------

@pytest.mark.parametrize("when,expected", [
    (datetime(2026, 10, 23, 20, 59, tzinfo=IST), False),  # Fri before 21:00
    (datetime(2026, 10, 23, 21, 0, tzinfo=IST), True),    # Fri 21:00
    (datetime(2026, 10, 24, 12, 0, tzinfo=IST), True),    # Sat
    (datetime(2026, 10, 25, 23, 59, tzinfo=IST), True),   # Sun night
    (datetime(2026, 10, 26, 6, 59, tzinfo=IST), True),    # Mon early
    (datetime(2026, 10, 26, 7, 0, tzinfo=IST), False),    # Mon 07:00
    (datetime(2026, 10, 21, 12, 0, tzinfo=IST), False),   # Wed
])
def test_off_window(when, expected):
    assert Settings().in_off_window(when) is expected


def test_off_window_custom_hours():
    s = Settings(weekend_start_day="sat", weekend_start_time=time(0, 0), weekend_end_day="mon", weekend_end_time=time(8, 0))
    assert not s.in_off_window(datetime(2026, 10, 23, 23, 0, tzinfo=IST))
    assert s.in_off_window(datetime(2026, 10, 26, 7, 59, tzinfo=IST))


def test_managed_namespaces(setup):
    _, kube, _, scaler = setup
    kube.namespaces = ["staging", "default", "dev1", "dev4", "devtools-x", "kube-system", "monitoring", "ml-models", "prod"]
    assert scaler.managed_namespaces() == ["staging", "dev1", "dev4", "devtools-x", "monitoring", "ml-models"]


def test_sleep_then_wake_restores_replicas(setup):
    _, kube, _, scaler = setup
    scaler.sleep_namespace("dev1", "alice")
    w = kube.workloads
    assert [w[("dev1", "Deployment", "api")].replicas, w[("dev1", "StatefulSet", "mongo")].replicas] == [0, 0]
    assert w[("dev1", "Deployment", "api")].original_replicas == 2
    assert w[("dev1", "Deployment", "idle")].original_replicas is None  # was already 0
    assert all(f.suspended for f in kube.flux_objects("dev1", ""))
    assert "dev1" in kube.cronjobs_suspended
    assert scaler.namespace_status("dev1").state == "asleep"

    scaler.wake_namespace("dev1", "alice")
    assert w[("dev1", "Deployment", "api")].replicas == 2
    assert w[("dev1", "StatefulSet", "mongo")].replicas == 1
    assert w[("dev1", "Deployment", "idle")].replicas == 0
    assert all(wl.original_replicas is None for wl in w.values())
    assert not any(f.suspended for f in kube.flux_objects("dev1", ""))
    assert "dev1" not in kube.cronjobs_suspended


def test_wake_does_not_resume_flux_suspended_by_someone_else(setup):
    _, kube, _, scaler = setup
    kube.flux[("Kustomization", "apps-dev1")].suspended = True  # manual `flux suspend`
    scaler.sleep_namespace("dev1", "alice")
    scaler.wake_namespace("dev1", "alice")
    assert kube.flux[("Kustomization", "apps-dev1")].suspended


def test_sleep_twice_keeps_original_replicas(setup):
    _, kube, _, scaler = setup
    scaler.sleep_namespace("dev1", "a")
    scaler.scale_workload("dev1", "Deployment", "api", 1, "a")  # partially woken
    scaler.sleep_namespace("dev1", "a")
    assert kube.workloads[("dev1", "Deployment", "api")].original_replicas == 2
    scaler.wake_namespace("dev1", "a")
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2


def test_protected_namespace_refused(setup):
    _, _, _, scaler = setup
    with pytest.raises(PermissionError):
        scaler.sleep_namespace("kube-system", "a")


def test_flux_namespace_always_protected_when_flux_enabled(setup):
    settings, _, _, scaler = setup
    settings.protected_namespaces = []
    settings.managed_namespaces = ["*"]
    settings.flux_namespace = "gitops"
    assert scaler.is_protected("gitops")
    settings.flux_enabled = False
    assert not scaler.is_protected("gitops")


def test_sleep_refused_without_flux_isolation(setup):
    _, kube, _, scaler = setup
    del kube.flux[("Kustomization", "apps-dev1")]
    with pytest.raises(RuntimeError, match="Flux would revert"):
        scaler.sleep_namespace("dev1", "a")
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2


def test_isolation_error_names_configured_label(setup, monkeypatch):
    monkeypatch.setenv("SIESTA_LABEL_PREFIX", "sleep.example.com")
    _, kube, pools, _ = setup
    settings = FixedClockSettings()
    del kube.flux[("Kustomization", "apps-dev1")]
    with pytest.raises(RuntimeError, match="sleep.example.com/namespace=dev1"):
        Scaler(kube, pools, State(settings), settings).sleep_namespace("dev1", "a")


def test_weekend_cycle(setup):
    settings, kube, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.scale_down_all()
    assert pools.get("userpool").count == 0
    assert pools.get("systempool").count == 1
    # User pool first and waited on; system pool last and not waited on (it may drain this pod)
    assert pools.calls == [("userpool", 0, True), ("systempool", 1, False)]
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 0
    assert kube.workloads[("kube-system", "Deployment", "coredns")].replicas == 2
    assert scaler.state.pool_counts() == {"userpool": 3, "systempool": 4}

    # Saturday: a developer wakes dev1 -> nodes come back, lease is set
    settings.fixed_now = datetime(2026, 10, 24, 10, 0, tzinfo=IST)
    scaler.wake_namespace("dev1", "bob")
    assert pools.get("userpool").count == 3
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 0
    assert "dev1" in scaler.state.active_leases()

    # Lease still valid: nothing changes
    settings.fixed_now = datetime(2026, 10, 24, 17, 0, tzinfo=IST)
    scaler.expire_leases()
    assert pools.get("userpool").count == 3

    # Lease expired: dev1 sleeps, pools go to 0
    settings.fixed_now = datetime(2026, 10, 24, 18, 1, tzinfo=IST)
    scaler.expire_leases()
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 0
    assert pools.get("userpool").count == 0

    # Monday morning
    settings.fixed_now = datetime(2026, 10, 26, 7, 0, tzinfo=IST)
    scaler.scale_up_all()
    assert pools.get("userpool").count == 3
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 1


def test_expire_leases_noop_on_weekday(setup):
    _, kube, pools, scaler = setup
    scaler.expire_leases()
    assert pools.get("userpool").count == 3
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2


def test_weekend_down_keeps_nodes_if_a_namespace_fails(setup):
    settings, kube, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)

    def boom(ns):
        if ns == "monitoring":
            raise RuntimeError("api error")
    kube.suspend_cronjobs = boom
    with pytest.raises(RuntimeError):
        scaler.scale_down_all()
    assert pools.get("userpool").count == 3


def test_weekend_up_restores_system_pool_first(setup):
    settings, _, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.scale_down_all()
    pools.calls.clear()
    settings.fixed_now = datetime(2026, 10, 26, 7, 0, tzinfo=IST)
    scaler.scale_up_all()
    assert pools.calls == [("systempool", 4, True), ("userpool", 3, True)]


def test_wake_on_weekend_leaves_system_pool_small(setup):
    settings, _, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.scale_down_all()
    settings.fixed_now = datetime(2026, 10, 24, 10, 0, tzinfo=IST)
    scaler.wake_namespace("dev1", "bob")
    assert pools.get("userpool").count == 3
    assert pools.get("systempool").count == 1


def test_weekend_manual_resize_does_not_change_monday_size(setup):
    settings, _, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.scale_down_all()
    settings.fixed_now = datetime(2026, 10, 24, 10, 0, tzinfo=IST)
    scaler.scale_pool("userpool", 2, "bob")
    scaler.scale_pool("userpool", 1, "bob")  # shrinking during the weekend must not overwrite the saved 3
    scaler.expire_leases()
    assert pools.get("userpool").count == 0
    settings.fixed_now = datetime(2026, 10, 26, 7, 0, tzinfo=IST)
    scaler.scale_up_all()
    assert pools.get("userpool").count == 3


def test_weekday_resize_updates_saved_size(setup):
    _, _, pools, scaler = setup
    scaler.scale_pool("userpool", 2, "ops")
    assert scaler.state.pool_counts()["userpool"] == 3
    scaler.scale_pool("userpool", 5, "ops")
    scaler.scale_pool("userpool", 4, "ops")
    assert scaler.state.pool_counts()["userpool"] == 5


def test_system_pool_cannot_go_to_zero(setup):
    _, _, pools, scaler = setup
    with pytest.raises(ValueError, match="at least 1"):
        scaler.scale_pool("systempool", 0, "a")
    assert pools.get("systempool").count == 4


def test_system_pool_not_in_weekend_counts_is_left_alone(setup):
    settings, _, pools, scaler = setup
    settings.weekend_node_counts = {}
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.scale_down_all()
    assert pools.get("systempool").count == 4
    assert pools.get("userpool").count == 0


def test_missing_setting_fails(monkeypatch):
    monkeypatch.delenv("SIESTA_AKS_CLUSTER_NAME")
    with pytest.raises(ValueError, match="SIESTA_AKS_CLUSTER_NAME"):
        Settings()


@pytest.mark.parametrize("key,value", [
    ("SIESTA_WEEKEND_START_DAY", "friday"),
    ("SIESTA_TIMEZONE", "Asia/Bangalore"),
    ("SIESTA_WEEKEND_NODE_COUNTS", "systempool=1"),
])
def test_invalid_setting_fails(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        Settings()


# --- nightly & schedule --------------------------------------------------------

@pytest.mark.parametrize("when,nightly,expected", [
    (datetime(2026, 10, 21, 21, 0, tzinfo=IST), True, True),     # Wed 21:00
    (datetime(2026, 10, 22, 3, 0, tzinfo=IST), True, True),      # Thu 03:00
    (datetime(2026, 10, 22, 7, 0, tzinfo=IST), True, False),     # Thu 07:00
    (datetime(2026, 10, 22, 12, 0, tzinfo=IST), True, False),    # Thu noon
    (datetime(2026, 10, 21, 23, 0, tzinfo=IST), False, False),   # Wed night, nightly off
    (datetime(2026, 10, 24, 12, 0, tzinfo=IST), False, True),    # Sat: weekend regardless
    (datetime(2026, 10, 24, 12, 0, tzinfo=IST), True, True),
])
def test_nightly_window(when, nightly, expected):
    assert Settings(nightly_enabled=nightly).in_off_window(when) is expected


def test_weekend_and_nightly_times_are_independent():
    s = Settings(nightly_enabled=True, nightly_start_time=time(22, 0), nightly_end_time=time(6, 0),
                 weekend_start_time=time(19, 0), weekend_end_time=time(9, 0))
    assert not s.in_off_window(datetime(2026, 10, 21, 21, 30, tzinfo=IST))  # Wed 21:30
    assert s.in_off_window(datetime(2026, 10, 21, 22, 0, tzinfo=IST))       # Wed 22:00
    assert not s.in_off_window(datetime(2026, 10, 22, 6, 0, tzinfo=IST))    # Thu 06:00
    assert s.in_off_window(datetime(2026, 10, 23, 19, 0, tzinfo=IST))       # Fri 19:00: weekend
    assert s.in_off_window(datetime(2026, 10, 26, 8, 59, tzinfo=IST))       # Mon 08:59
    assert not s.in_off_window(datetime(2026, 10, 26, 9, 0, tzinfo=IST))
    # Thursday night ends Fri 06:00 and Friday daytime is working hours
    assert not s.in_off_window(datetime(2026, 10, 23, 12, 0, tzinfo=IST))
    # Friday night and the weekend merge into one window
    assert s.current_off_window(datetime(2026, 10, 24, 3, 0, tzinfo=IST)) == (
        datetime(2026, 10, 23, 19, 0, tzinfo=IST), datetime(2026, 10, 26, 9, 0, tzinfo=IST))


def test_nightly_window_not_wrapping_midnight():
    s = Settings(nightly_enabled=True, nightly_start_time=time(1, 0), nightly_end_time=time(5, 0))
    assert s.in_off_window(datetime(2026, 10, 21, 3, 0, tzinfo=IST))
    assert not s.in_off_window(datetime(2026, 10, 21, 23, 0, tzinfo=IST))


@pytest.mark.parametrize("now,nightly,expected", [
    (datetime(2026, 10, 21, 22, 0, tzinfo=IST), True, datetime(2026, 10, 22, 7, 0, tzinfo=IST)),
    (datetime(2026, 10, 22, 3, 0, tzinfo=IST), True, datetime(2026, 10, 22, 7, 0, tzinfo=IST)),
    (datetime(2026, 10, 23, 22, 0, tzinfo=IST), True, datetime(2026, 10, 26, 7, 0, tzinfo=IST)),   # Fri night
    (datetime(2026, 10, 24, 10, 0, tzinfo=IST), False, datetime(2026, 10, 26, 7, 0, tzinfo=IST)),  # Sat
    (datetime(2026, 10, 22, 12, 0, tzinfo=IST), True, None),
])
def test_off_window_ends_at(now, nightly, expected):
    assert Settings(nightly_enabled=nightly).off_window_ends_at(now) == expected


def at(settings, scaler, when):
    settings.fixed_now = when
    scaler.run_schedule()


def api_replicas(kube):
    return kube.workloads[("dev1", "Deployment", "api")].replicas


def test_schedule_nightly_cycle(setup):
    settings, kube, pools, scaler = setup
    settings.nightly_enabled = True
    at(settings, scaler, datetime(2026, 10, 20, 20, 55, tzinfo=IST))  # Tue, before the window
    assert api_replicas(kube) == 2
    at(settings, scaler, datetime(2026, 10, 20, 21, 0, tzinfo=IST))
    assert (pools.get("userpool").count, api_replicas(kube)) == (0, 0)
    at(settings, scaler, datetime(2026, 10, 21, 7, 0, tzinfo=IST))
    assert (pools.get("userpool").count, api_replicas(kube)) == (3, 2)
    assert pools.get("systempool").count == 4


def test_schedule_acts_once_per_window(setup):
    settings, kube, pools, scaler = setup
    settings.nightly_enabled = True
    at(settings, scaler, datetime(2026, 10, 20, 21, 0, tzinfo=IST))
    settings.fixed_now = datetime(2026, 10, 20, 22, 0, tzinfo=IST)
    scaler.wake_namespace("dev1", "night-owl")
    at(settings, scaler, datetime(2026, 10, 20, 22, 5, tzinfo=IST))  # later run must not undo the wake
    assert api_replicas(kube) == 2
    at(settings, scaler, datetime(2026, 10, 21, 7, 0, tzinfo=IST))
    scheduled_wakes = lambda: [a for a in scaler.state.recent_audit(1000) if a["action"] == "wake" and a["actor"] == "schedule"]
    assert len(scheduled_wakes()) == 2  # dev1 + monitoring
    at(settings, scaler, datetime(2026, 10, 21, 7, 5, tzinfo=IST))
    assert len(scheduled_wakes()) == 2  # 07:05 run doesn't repeat it


def test_schedule_nightly_disabled_only_weekend(setup):
    settings, kube, pools, scaler = setup
    for when in (datetime(2026, 10, 20, 21, 0, tzinfo=IST), datetime(2026, 10, 21, 7, 0, tzinfo=IST)):
        at(settings, scaler, when)
        assert api_replicas(kube) == 2
    at(settings, scaler, datetime(2026, 10, 23, 21, 0, tzinfo=IST))
    assert api_replicas(kube) == 0
    for when in (datetime(2026, 10, 24, 7, 0, tzinfo=IST), datetime(2026, 10, 25, 7, 0, tzinfo=IST)):
        at(settings, scaler, when)
        assert pools.get("userpool").count == 0
    at(settings, scaler, datetime(2026, 10, 26, 7, 25, tzinfo=IST))  # missed runs: catches up later
    assert (pools.get("userpool").count, api_replicas(kube)) == (3, 2)


def test_schedule_different_weekend_and_night_times(setup):
    settings, kube, pools, scaler = setup
    settings.nightly_enabled = True
    settings.nightly_start_time, settings.nightly_end_time = time(23, 0), time(6, 0)
    settings.weekend_start_time, settings.weekend_end_time = time(18, 0), time(9, 0)
    at(settings, scaler, datetime(2026, 10, 22, 22, 0, tzinfo=IST))  # Thu 22:00: not yet
    assert api_replicas(kube) == 2
    at(settings, scaler, datetime(2026, 10, 22, 23, 0, tzinfo=IST))
    assert api_replicas(kube) == 0
    at(settings, scaler, datetime(2026, 10, 23, 6, 0, tzinfo=IST))   # Fri morning
    assert api_replicas(kube) == 2
    at(settings, scaler, datetime(2026, 10, 23, 18, 0, tzinfo=IST))  # Fri 18:00 weekend starts
    assert api_replicas(kube) == 0
    at(settings, scaler, datetime(2026, 10, 26, 6, 0, tzinfo=IST))   # Mon 06:00: weekend still on
    assert api_replicas(kube) == 0
    at(settings, scaler, datetime(2026, 10, 26, 9, 0, tzinfo=IST))
    assert api_replicas(kube) == 2


def test_schedule_does_not_wake_what_it_did_not_sleep(setup):
    settings, kube, pools, scaler = setup
    settings.nightly_enabled = True
    settings.fixed_now = datetime(2026, 10, 21, 12, 0, tzinfo=IST)
    scaler.sleep_namespace("dev1", "alice")  # slept by hand during the day
    at(settings, scaler, datetime(2026, 10, 21, 13, 0, tzinfo=IST))  # first ever run, after a night it didn't handle
    assert api_replicas(kube) == 0


def test_schedule_night_lease_expires(setup):
    settings, kube, pools, scaler = setup
    settings.nightly_enabled = True
    at(settings, scaler, datetime(2026, 10, 20, 21, 0, tzinfo=IST))
    settings.fixed_now = datetime(2026, 10, 20, 22, 0, tzinfo=IST)
    scaler.wake_namespace("dev1", "night-owl")
    assert pools.get("userpool").count == 3
    at(settings, scaler, datetime(2026, 10, 21, 6, 5, tzinfo=IST))  # lease (8h) ran out at 06:00
    assert (pools.get("userpool").count, api_replicas(kube)) == (0, 0)
    at(settings, scaler, datetime(2026, 10, 21, 7, 0, tzinfo=IST))
    assert (pools.get("userpool").count, api_replicas(kube)) == (3, 2)


# --- state persistence ----------------------------------------------------------

def test_state_survives_restart(setup):
    settings, _, _, scaler = setup
    scaler.state.save_pool_count("userpool", 3, overwrite=True)
    scaler.state.set_lease("dev1", "2026-10-24T18:00:00+05:30", "bob")
    scaler.state.set_schedule_mark("down", "2026-10-23T21:00:00+05:30")
    scaler.state.audit("bob", "wake", "dev1")
    reopened = State(settings)  # new process, same file
    assert reopened.pool_counts() == {"userpool": 3}
    assert reopened.leases() == {"dev1": {"until": "2026-10-24T18:00:00+05:30", "by": "bob"}}
    assert reopened.schedule_marks() == {"down": "2026-10-23T21:00:00+05:30"}
    assert reopened.recent_audit()[0]["actor"] == "bob"


def test_save_pool_count_overwrite(setup):
    _, _, _, scaler = setup
    scaler.state.save_pool_count("p", 3, overwrite=False)
    scaler.state.save_pool_count("p", 1, overwrite=False)
    assert scaler.state.pool_counts() == {"p": 3}
    scaler.state.save_pool_count("p", 5, overwrite=True)
    assert scaler.state.pool_counts() == {"p": 5}


def test_recent_audit_newest_first(setup):
    _, _, _, scaler = setup
    for i in range(5):
        scaler.state.audit("a", "scale", f"t{i}")
    assert [a["target"] for a in scaler.state.recent_audit(3)] == ["t4", "t3", "t2"]


# --- clusters without Flux (EKS) / with KEDA -----------------------------------

def test_flux_disabled_sleeps_without_kustomization(setup):
    settings, kube, _, scaler = setup
    settings.flux_enabled = False
    kube.flux.clear()
    scaler.sleep_namespace("dev1", "alice")  # no "Flux would revert" refusal
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 0
    scaler.wake_namespace("dev1", "alice")
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert scaler.namespace_status("dev1").flux == []


def test_keda_paused_on_sleep_and_resumed_on_wake(setup):
    settings, kube, _, scaler = setup
    settings.keda_enabled = True
    kube.keda = {"job": KedaObject("ScaledJob", "dev1", "job", False, False),
                 "other": KedaObject("ScaledObject", "dev1", "other", True, False)}  # paused by someone else
    scaler.sleep_namespace("dev1", "alice")
    assert kube.keda["job"].paused and kube.keda["job"].paused_by_us
    scaler.wake_namespace("dev1", "alice")
    assert not kube.keda["job"].paused
    assert kube.keda["other"].paused  # not ours, left alone


def test_keda_untouched_when_disabled(setup):
    _, kube, _, scaler = setup
    kube.keda = {"job": KedaObject("ScaledJob", "dev1", "job", False, False)}
    scaler.sleep_namespace("dev1", "alice")
    assert not kube.keda["job"].paused


def test_eks_with_flux_and_keda(setup):
    settings, kube, _, scaler = setup
    settings.provider, settings.keda_enabled = "eks", True  # flux_enabled stays on
    kube.flux = {("Kustomization", n): FluxObject("Kustomization", "flux-system", n, False, False)
                 for n in ("apps-dev1", "dev1-reqs", "dev1-base")}  # several Kustomizations per namespace
    kube.flux_objects = lambda ns, flux_ns: [FluxObject(**vars(f)) for f in kube.flux.values()
                                             if f.name.removeprefix("apps-").split("-")[0] == ns]
    kube.keda = {"job": KedaObject("ScaledJob", "dev1", "job", False, False)}
    scaler.sleep_namespace("dev1", "alice")
    assert all(f.suspended_by_us for f in kube.flux.values())
    assert kube.keda["job"].paused_by_us
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 0
    scaler.wake_namespace("dev1", "alice")
    assert not any(f.suspended for f in kube.flux.values())
    assert not kube.keda["job"].paused
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2


def test_eks_with_flux_still_requires_isolation(setup):
    settings, kube, _, scaler = setup
    settings.provider = "eks"
    del kube.flux[("Kustomization", "apps-dev1")]
    with pytest.raises(RuntimeError, match="Flux would revert"):
        scaler.sleep_namespace("dev1", "a")


def test_provider_requires_its_own_settings(monkeypatch):
    monkeypatch.setenv("SIESTA_PROVIDER", "eks")
    with pytest.raises(ValueError, match="SIESTA_AWS_REGION, SIESTA_EKS_CLUSTER_NAME"):
        Settings()
    monkeypatch.setenv("SIESTA_AWS_REGION", "us-east-1")
    monkeypatch.setenv("SIESTA_EKS_CLUSTER_NAME", "demo")
    assert Settings().cluster_name == "demo"


def test_namespace_owner_is_stored_shown_and_cleared(setup):
    _, _, _, scaler = setup
    assert scaler.namespace_status("dev1").owner == ""
    scaler.set_owner("dev1", "  Priya   Sharma ", "alice")
    assert scaler.namespace_status("dev1").owner == "Priya Sharma"
    assert scaler.state.recent_audit(1)[0]["action"] == "set-owner"
    scaler.set_owner("dev1", "", "alice")
    assert scaler.namespace_status("dev1").owner == ""


def test_owner_of_protected_namespace_refused(setup):
    _, _, _, scaler = setup
    with pytest.raises(PermissionError):
        scaler.set_owner("kube-system", "bob", "alice")


# --- Argo CD --------------------------------------------------------------------

AUTO = {"prune": True, "selfHeal": True}


@pytest.fixture
def argo(setup):
    settings, kube, pools, scaler = setup
    settings.flux_enabled, settings.argocd_enabled = False, True
    kube.flux.clear()
    kube.argocd = {
        "dev1": ("dev1", ArgoApp("argocd", "dev1", dict(AUTO), None)),
        "dev1-db": ("dev1", ArgoApp("team-a", "dev1-db", {}, None)),        # apps-in-any-namespace, default policy
        "dev1-manual": ("dev1", ArgoApp("argocd", "dev1-manual", None, None)),  # manual sync, not ours to touch
        "monitoring": ("monitoring", ArgoApp("argocd", "monitoring", dict(AUTO), None)),
    }
    return settings, kube, pools, scaler


def test_argocd_auto_sync_off_on_sleep_and_restored_on_wake(argo):
    _, kube, _, scaler = argo
    scaler.sleep_namespace("dev1", "alice")
    apps = {n: a for n, (_, a) in kube.argocd.items()}
    assert apps["dev1"].automated is None and apps["dev1-db"].automated is None
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 0
    assert scaler.namespace_status("dev1").state == "asleep"
    assert apps["monitoring"].automated == AUTO  # other namespace untouched
    scaler.wake_namespace("dev1", "alice")
    assert apps["dev1"].automated == AUTO and apps["dev1-db"].automated == {}
    assert apps["dev1-manual"].automated is None  # was manual before, stays manual
    assert ("pause", "dev1-manual") not in kube.argocd_calls and ("resume", "dev1-manual") not in kube.argocd_calls
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2


def test_argocd_resumed_after_replicas_restored(argo):
    _, kube, _, scaler = argo
    scaler.sleep_namespace("dev1", "alice")
    replicas_when_resumed = []
    resume = kube.resume_argocd_app
    kube.resume_argocd_app = lambda app: (
        replicas_when_resumed.append(kube.workloads[("dev1", "Deployment", "api")].replicas), resume(app))
    scaler.wake_namespace("dev1", "alice")
    assert replicas_when_resumed and set(replicas_when_resumed) == {2}


def test_argocd_sleep_refused_without_labelled_application(argo):
    settings, kube, _, scaler = argo
    kube.argocd = {k: v for k, v in kube.argocd.items() if v[0] != "dev1"}
    with pytest.raises(RuntimeError, match="no Argo CD Application labelled kube-siesta.io/namespace=dev1"):
        scaler.sleep_namespace("dev1", "a")
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    settings.require_argocd_isolation = False
    scaler.sleep_namespace("dev1", "a")
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 0


def test_argocd_reenabled_by_parent_keeps_first_saved_policy(argo):
    _, kube, _, scaler = argo
    scaler.sleep_namespace("dev1", "alice")
    app = kube.argocd["dev1"][1]
    app.automated = {"selfHeal": False}  # a parent app synced the child back while dev1 slept
    scaler.scale_workload("dev1", "Deployment", "api", 1, "alice")
    assert app.automated is None
    scaler.wake_namespace("dev1", "alice")
    assert app.automated == AUTO


def test_argocd_namespace_always_protected(argo):
    settings, _, _, scaler = argo
    assert scaler.is_protected("argocd")
    settings.argocd_enabled = False
    assert not scaler.is_protected("argocd")


def test_argocd_untouched_when_disabled(argo):
    settings, kube, _, scaler = argo
    settings.argocd_enabled = False
    scaler.sleep_namespace("dev1", "alice")
    assert kube.argocd_calls == []
    assert scaler.namespace_status("dev1").argocd == []


# --- wake-up sequence ---------------------------------------------------------

SATURDAY = datetime(2026, 10, 24, 12, 0, tzinfo=IST)  # inside the weekend off window


def scaled(kube, ns=None):
    """Order in which workloads were scaled up, as "Kind/ns/name"."""
    return [f"{e[1]}/{e[2]}" for e in kube.events
            if e[0] == "scale" and e[3] > 0 and (ns is None or e[2].startswith(f"{ns}/"))]


def test_wake_starts_statefulsets_before_deployments_and_resumes_the_rest_last(setup):
    _, kube, _, scaler = setup
    scaler.sleep_namespace("dev1", "alice")
    kube.events.clear()
    scaler.wake_namespace("dev1", "alice")
    assert kube.events == [
        ("scale", "StatefulSet", "dev1/mongo", 1),
        ("scale", "Deployment", "dev1/api", 2),
        ("resume-cronjobs", "dev1"),
        ("resume-flux", "api"),        # HelmRelease
        ("resume-flux", "apps-dev1"),  # then its Kustomization
    ]


def test_wake_waits_for_statefulsets_to_be_ready_before_deployments(setup):
    _, kube, _, scaler = setup
    scaler.sleep_namespace("dev1", "alice")
    kube.slow = {"mongo"}
    kube.events.clear()
    scaler.wake_namespace("dev1", "alice")
    assert [e[0] for e in kube.events][:3] == ["scale", "wait", "scale"]
    assert kube.events[0][1] == "StatefulSet" and kube.events[2][1] == "Deployment"


def test_wake_carries_on_after_ready_timeout(setup):
    settings, kube, _, scaler = setup
    settings.wake_ready_timeout_seconds = 60
    clock = iter(range(0, 10_000, 5))  # every poll moves the clock 5s
    scaler._monotonic = lambda: next(clock)
    scaler.sleep_namespace("dev1", "alice")
    kube.stuck = {"mongo"}
    scaler.wake_namespace("dev1", "alice")
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2  # not left asleep
    timeouts = [a for a in scaler.state.recent_audit() if a["action"] == "wake-timeout"]
    assert timeouts and "StatefulSet/dev1/mongo" in timeouts[0]["target"]


def test_wake_ready_timeout_zero_does_not_wait(setup):
    settings, kube, _, scaler = setup
    settings.wake_ready_timeout_seconds = 0
    scaler.sleep_namespace("dev1", "alice")
    kube.stuck = {"mongo"}
    kube.events.clear()
    scaler.wake_namespace("dev1", "alice")
    assert ("wait",) not in kube.events
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2


@pytest.fixture
def ordered(setup):
    """dev1 depends on the db namespace, which depends on mq; all three are managed."""
    settings, kube, pools, scaler = setup
    settings.managed_namespaces = ["dev*", "db", "mq*"]
    settings.wake_first_namespaces = ["mq*", "db"]
    settings.flux_enabled = False
    for w in (wl("db", "postgres", 1, "StatefulSet"), wl("db", "pgbouncer", 1),
              wl("mq1", "rabbit", 1, "StatefulSet"), wl("dev1", "worker", 1)):
        kube.workloads[(w.namespace, w.kind, w.name)] = w
    kube.namespaces = ["db", "dev1", "kube-system", "monitoring", "mq1"]
    return settings, kube, pools, scaler


def test_scheduled_wake_follows_wake_first_order(ordered):
    settings, kube, pools, scaler = ordered
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.run_schedule()  # Friday night: everything down
    kube.events.clear()
    settings.fixed_now = datetime(2026, 10, 26, 7, 0, tzinfo=IST)
    scaler.run_schedule()  # Monday morning: back up
    order = scaled(kube)
    assert order.index("StatefulSet/mq1/rabbit") < order.index("StatefulSet/db/postgres")
    # db is fully up, Deployments included, before any app namespace starts
    assert order.index("Deployment/db/pgbouncer") < order.index("StatefulSet/dev1/mongo")
    # in the app namespaces, every StatefulSet starts before any Deployment
    app = [o for o in order if "/dev1/" in o]
    assert app[0] == "StatefulSet/dev1/mongo" and all(o.startswith("Deployment/") for o in app[1:])
    assert pools.calls[-1][0] == "userpool"  # node pools came back before the namespaces
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 1  # last group woken too


def test_on_demand_wake_ignores_wake_first_namespaces(ordered):
    settings, kube, _, scaler = ordered
    settings.fixed_now = SATURDAY
    for ns in ("db", "mq1", "dev1"):
        scaler.sleep_namespace(ns, "schedule")
    kube.events.clear()
    scaler.wake_namespace("dev1", "alice")
    assert {o.split("/")[1] for o in scaled(kube)} == {"dev1"}
    assert set(scaler.state.active_leases()) == {"dev1"}


# --- node pools chosen when waking one namespace in off hours ----------------

@pytest.fixture
def weekend(setup):
    """Saturday after the scheduled scale-down: userpool at 0 (3 saved), plus a second user pool."""
    settings, kube, pools, scaler = setup
    pools.pools["gpupool"] = NodePool("gpupool", "User", "NC6", 2, False, "Succeeded", False)
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.run_schedule()
    settings.fixed_now = SATURDAY
    pools.calls.clear()
    return settings, kube, pools, scaler


def test_wake_pool_choices_cover_user_pools_only(weekend):
    _, _, _, scaler = weekend
    choices = {c["pool"].name: c for c in scaler.wake_pool_choices()}
    assert set(choices) == {"userpool", "gpupool"}  # never the system pool
    assert (choices["userpool"]["suggested"], choices["userpool"]["max"], choices["userpool"]["saved"]) == (1, 3, 3)


def test_wake_with_chosen_nodes_grows_only_those_pools(weekend):
    _, kube, pools, scaler = weekend
    scaler.wake_namespace("dev1", "alice", nodes={"userpool": 1, "gpupool": 0})
    assert pools.calls == [("userpool", 1, True)]  # gpupool left at 0, not restored to 2
    assert pools.get("gpupool").count == 0
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert scaler.state.pool_counts()["userpool"] == 3  # Monday still restores the working-hours size


def test_wake_with_chosen_nodes_never_shrinks(weekend):
    _, _, pools, scaler = weekend
    scaler.scale_pool("userpool", 2, "bob")
    pools.calls.clear()
    scaler.wake_namespace("dev1", "alice", nodes={"userpool": 1})
    assert pools.calls == [] and pools.get("userpool").count == 2


@pytest.mark.parametrize("nodes", [{"userpool": 4}, {"userpool": -1}, {"systempool": 2}, {"nope": 1}])
def test_wake_with_invalid_node_counts_refused_before_scaling(weekend, nodes):
    _, kube, pools, scaler = weekend
    with pytest.raises(ValueError):
        scaler.wake_namespace("dev1", "alice", nodes=nodes)
    assert pools.calls == []
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 0


def test_single_workload_scaling_refused_during_off_hours(weekend):
    _, kube, pools, scaler = weekend
    with pytest.raises(PermissionError, match="off hours"):
        scaler.scale_workload("dev1", "Deployment", "api", 1, "alice")
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 0 and pools.calls == []
    scaler.scale_pool("userpool", 1, "alice")  # node pools can still be scaled
    assert pools.calls == [("userpool", 1, True)]


# --- manual wake: namespaces and node pools left down when off hours end -----

FRIDAY_NIGHT = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
MONDAY_MORNING = datetime(2026, 10, 26, 7, 0, tzinfo=IST)


def test_manual_wake_namespaces_stay_asleep_after_off_hours(setup):
    settings, kube, pools, scaler = setup
    settings.manual_wake_namespaces = ["dev*"]
    settings.wake_first_namespaces = ["dev1"]  # being first in the wake order doesn't wake it either
    at(settings, scaler, FRIDAY_NIGHT)
    assert api_replicas(kube) == 0
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 0
    at(settings, scaler, MONDAY_MORNING)
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 1
    assert api_replicas(kube) == 0
    assert kube.workloads[("dev1", "StatefulSet", "mongo")].replicas == 0
    status = scaler.namespace_status("dev1")
    assert status.state == "asleep" and status.manual_wake
    assert not scaler.namespace_status("monitoring").manual_wake
    assert pools.get("userpool").count == 3  # pools not listed still come back


def test_manual_wake_everything_leaves_cluster_down(setup):
    settings, kube, pools, scaler = setup
    settings.manual_wake_namespaces = ["*"]
    settings.manual_wake_nodepools = ["*"]
    at(settings, scaler, FRIDAY_NIGHT)
    assert (pools.get("userpool").count, pools.get("systempool").count) == (0, 1)
    scaler.state.set_lease("dev1", "2026-10-26T12:00:00+05:30", "bob")  # left over from the weekend
    pools.calls.clear()
    at(settings, scaler, MONDAY_MORNING)
    assert pools.calls == []
    assert (pools.get("userpool").count, pools.get("systempool").count) == (0, 1)
    assert api_replicas(kube) == 0
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 0
    assert scaler.state.leases() == {}
    start = settings.previous_off_window(MONDAY_MORNING)[0].isoformat()
    assert scaler.state.schedule_marks()["up"] == start
    audits = len(scaler.state.recent_audit(1000))
    at(settings, scaler, datetime(2026, 10, 26, 7, 5, tzinfo=IST))  # later runs do nothing
    assert pools.calls == [] and len(scaler.state.recent_audit(1000)) == audits
    assert scaler.state.pool_counts() == {"userpool": 3, "systempool": 4}  # still known for a manual scale-up


def test_manual_wake_nodepool_stays_down_after_off_hours(setup):
    settings, kube, pools, scaler = setup
    pools.pools["gpupool"] = NodePool("gpupool", "User", "NC6", 2, False, "Succeeded", False)
    settings.manual_wake_nodepools = ["gpupool"]
    at(settings, scaler, FRIDAY_NIGHT)
    assert pools.get("gpupool").count == 0
    at(settings, scaler, MONDAY_MORNING)
    assert (pools.get("systempool").count, pools.get("userpool").count, pools.get("gpupool").count) == (4, 3, 0)
    assert scaler.state.pool_counts()["gpupool"] == 2
    # Nothing done during working hours brings it up by itself
    scaler.ensure_nodes("alice")
    scaler.scale_workload("dev1", "Deployment", "api", 1, "alice")
    scaler.sleep_namespace("monitoring", "alice")
    scaler.wake_namespace("monitoring", "alice")
    assert pools.get("gpupool").count == 0
    # With every user pool at 0, a workload scale-up restores userpool but not gpupool
    pools.pools["userpool"].count = 0
    scaler.scale_workload("dev1", "Deployment", "api", 2, "alice")
    assert (pools.get("userpool").count, pools.get("gpupool").count) == (3, 0)


def test_manual_wake_nodepool_keeps_saved_size_when_partly_woken(setup):
    settings, _, pools, scaler = setup
    settings.nightly_enabled = True
    pools.pools["gpupool"] = NodePool("gpupool", "User", "NC6", 3, False, "Succeeded", False)
    settings.manual_wake_nodepools = ["gpupool"]
    at(settings, scaler, FRIDAY_NIGHT)
    assert pools.get("gpupool").count == 0 and scaler.state.pool_counts()["gpupool"] == 3
    at(settings, scaler, MONDAY_MORNING)
    assert pools.get("gpupool").count == 0
    settings.fixed_now = datetime(2026, 10, 26, 10, 0, tzinfo=IST)
    scaler.wake_namespace("dev1", "alice", nodes={"gpupool": 1})
    assert pools.get("gpupool").count == 1
    at(settings, scaler, datetime(2026, 10, 26, 21, 0, tzinfo=IST))  # Monday night
    assert pools.get("gpupool").count == 0
    assert scaler.state.pool_counts()["gpupool"] == 3  # not shrunk to the 1 node used today
    at(settings, scaler, datetime(2026, 10, 27, 7, 0, tzinfo=IST))
    assert pools.get("gpupool").count == 0
    settings.fixed_now = datetime(2026, 10, 27, 10, 0, tzinfo=IST)
    scaler.scale_pool("gpupool", 5, "ops")  # grown past the saved size by hand
    at(settings, scaler, datetime(2026, 10, 27, 21, 0, tzinfo=IST))
    assert pools.get("gpupool").count == 0
    assert scaler.state.pool_counts()["gpupool"] == 5


def test_manual_wake_nodepool_saved_when_none_saved_yet(setup):
    settings, _, _, scaler = setup
    settings.manual_wake_nodepools = ["userpool"]
    at(settings, scaler, FRIDAY_NIGHT)
    assert scaler.state.pool_counts()["userpool"] == 3


def test_working_hours_wake_prompts_while_manual_wake_pool_is_down(setup):
    settings, kube, pools, scaler = setup
    settings.manual_wake_nodepools = ["userpool"]
    scaler.sleep_namespace("dev1", "schedule")
    pools.pools["userpool"].count = 0
    scaler.state.save_pool_count("userpool", 3, overwrite=True)
    assert not settings.in_off_window()
    assert scaler.wake_needs_node_prompt()
    choices = {c["pool"].name: c for c in scaler.wake_pool_choices()}
    assert (choices["userpool"]["suggested"], choices["userpool"]["max"]) == (1, 3)
    scaler.wake_namespace("dev1", "alice", nodes={"userpool": 1})
    assert pools.get("userpool").count == 1
    assert api_replicas(kube) == 2
    assert scaler.state.leases() == {}  # working hours: no lease
    assert scaler.wake_needs_node_prompt()  # still below its working-hours size
    scaler.scale_pool("userpool", 3, "ops")
    assert not scaler.wake_needs_node_prompt()


def test_working_hours_manual_wake_gpu_pool_suggested_zero(setup):
    settings, _, pools, scaler = setup
    pools.pools["gpupool"] = NodePool("gpupool", "User", "NC6", 0, False, "Succeeded", False)
    scaler.state.save_pool_count("gpupool", 2, overwrite=True)
    settings.manual_wake_nodepools = ["gpupool"]
    assert scaler.wake_needs_node_prompt()
    choices = {c["pool"].name: c for c in scaler.wake_pool_choices()}
    assert choices["gpupool"]["suggested"] == 0 and choices["gpupool"]["max"] == 2
    assert choices["userpool"]["suggested"] == 3
    # During off hours the usual default is suggested
    settings.fixed_now = SATURDAY
    assert {c["pool"].name: c for c in scaler.wake_pool_choices()}["gpupool"]["suggested"] == 1


def test_working_hours_no_prompt_when_pools_up(setup):
    _, _, _, scaler = setup
    assert not scaler.wake_needs_node_prompt()


# --- off-hours wake lease / scale-down retry --------------------------------

def test_wake_sets_lease_before_nodes_grow_and_wait(setup):
    settings, kube, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.scale_down_all()
    settings.fixed_now = datetime(2026, 10, 24, 10, 0, tzinfo=IST)
    seen = []

    real_ensure, real_wait = scaler.ensure_nodes, scaler._wait_ready

    def ensure_nodes(actor):
        seen.append(("ensure", "dev1" in scaler.state.active_leases()))
        scaler.expire_leases()  # the background scheduler fires while nodes boot
        real_ensure(actor)

    def wait_ready(workloads, actor):
        seen.append(("wait", "dev1" in scaler.state.active_leases()))
        scaler.expire_leases()  # ... and again while StatefulSets are starting
        assert pools.get("userpool").count == 3
        real_wait(workloads, actor)

    scaler.ensure_nodes = ensure_nodes
    scaler._wait_ready = wait_ready
    scaler.wake_namespace("dev1", "bob")
    assert seen == [("ensure", True), ("wait", True)]
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert pools.get("userpool").count == 3
    assert "dev1" in scaler.state.active_leases()


def test_scale_down_retry_keeps_manually_woken_namespace(setup):
    settings, kube, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    real_suspend = kube.suspend_cronjobs

    def boom(ns):
        if ns == "monitoring":
            raise RuntimeError("missing isolation label")
        real_suspend(ns)
    kube.suspend_cronjobs = boom
    with pytest.raises(RuntimeError):
        scaler.scale_down_all()

    # Someone wakes dev1 by hand; the scheduler's next tick retries the scale-down
    settings.fixed_now = datetime(2026, 10, 23, 21, 5, tzinfo=IST)
    scaler.state.set_lease("dev1", "2026-10-24T05:00:00+05:30", "bob")
    kube.workloads[("dev1", "Deployment", "api")].replicas = 2
    with pytest.raises(RuntimeError):
        scaler.scale_down_all()
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert "dev1" in scaler.state.active_leases()
    assert pools.get("userpool").count == 3


def test_scale_down_with_active_lease_keeps_pools_up(setup):
    settings, kube, pools, scaler = setup
    settings.fixed_now = datetime(2026, 10, 23, 21, 0, tzinfo=IST)
    scaler.state.set_lease("dev1", "2026-10-24T05:00:00+05:30", "bob")
    scaler.scale_down_all()
    assert kube.workloads[("dev1", "Deployment", "api")].replicas == 2
    assert kube.workloads[("monitoring", "Deployment", "grafana")].replicas == 0
    assert pools.get("userpool").count == 3
    assert "dev1" in scaler.state.active_leases()
