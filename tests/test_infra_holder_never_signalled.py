# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
#
# SPDX-License-Identifier: Apache-2.0
"""A root telemetry server in a container cgroup holds the device for as long as the node is up. It is
infrastructure: no gate waits on it and no reset, reclaim or escalation path signals it (spec 04 I6).

These tests use only the staged /proc tree and the public seams, so they run unchanged against the
tree before the fix, where a holder in a container's cgroup is a tenant and the escalation's holder
scan kills it."""

import os

import pytest

from tests.test_pre_reset_holder_scan import _Box
from tt_device_mcp import device_holders as dh
from tt_device_mcp import pre_reset_scan as prs

POD_CGROUP = "0::/kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod1.slice/cri-containerd-3f2a9c.scope\n"
TELEMETRY_PID = 4242


@pytest.fixture
def telemetry_pod(tmp_path, monkeypatch):
    """The device is held by uid 0 tt_telemetry_server, inside a kubepods container scope."""
    proc = tmp_path / "proc"
    pid_dir = proc / str(TELEMETRY_PID)
    pid_dir.mkdir(parents=True)
    (pid_dir / "cgroup").write_text(POD_CGROUP)
    (pid_dir / "comm").write_text("tt_telemetry_se\n")
    os.symlink("/opt/tt-telemetry/bin/tt_telemetry_server", pid_dir / "exe")
    driver = tmp_path / "driver"
    (driver / "0").mkdir(parents=True)
    (driver / "0" / "pids").write_text(f"{TELEMETRY_PID}\n")
    monkeypatch.setattr(dh, "SCOPE_PROC_DIR", str(proc))
    monkeypatch.setattr(dh, "DRIVER_PROC_DIR", str(driver))
    monkeypatch.setattr(dh, "_proc_uid", lambda pid: 0)
    monkeypatch.setattr(dh, "_process_holds_device", lambda pid: True)
    return dh.enumerate_device_holders()


def test_a_root_telemetry_server_in_a_pod_is_no_tenant_and_blocks_no_reset(telemetry_pod):
    (holder,) = telemetry_pod.holders
    assert dh.in_container(TELEMETRY_PID) is True and holder.contained is False
    assert dh.is_tenant(holder) is False
    assert telemetry_pod.foreign_holders(None) == []
    assert dh.evaluate_reset_gate(None, telemetry_pod).allowed is True


def test_reclaim_never_signals_a_root_telemetry_server_in_a_pod(telemetry_pod):
    signals = []
    res = dh.reclaim_foreign_holders(
        grace_sec=0,
        kill=lambda pid, sig: signals.append((pid, sig)),
        sleep=lambda _: None,
        rescan=lambda: telemetry_pod,
        read_starttime=lambda pid: "fixed",
        getpgid=lambda pid: pid,
    )
    assert signals == [] and res.signalled == [] and res.survivors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_yield", [False, True], ids=["operator-reset", "escalation"])
async def test_the_pre_reset_scan_never_signals_a_root_telemetry_server_in_a_pod(
    monkeypatch, telemetry_pod, foreign_yield
):
    """The hold-deadline escalation scans with foreign_yield: it killed the telemetry server, then reset."""
    box = _Box(monkeypatch, telemetry_pod.holders)
    monkeypatch.setattr(prs, "is_tenant", dh.is_tenant)
    result = await box.run(tenants_block=True, foreign_yield=foreign_yield)
    assert box.sent == {}
    assert result.killed == [] and result.tenants == []
    assert result.outcome == "clear" and result.refusal() == ""


def test_a_selecting_reclaim_never_signals_a_root_telemetry_server_in_a_pod(telemetry_pod):
    """The in-flight reader cut selects its own targets; infrastructure stays out of any selection."""
    signals = []
    res = dh.reclaim_foreign_holders(
        grace_sec=0,
        select=lambda h: True,
        kill=lambda pid, sig: signals.append((pid, sig)),
        sleep=lambda _: None,
        rescan=lambda: telemetry_pod,
        read_starttime=lambda pid: "fixed",
        getpgid=lambda pid: pid,
    )
    assert signals == [] and res.signalled == [] and res.survivors == []


def test_the_in_flight_reader_cut_skips_a_root_telemetry_server_in_a_pod(telemetry_pod):
    from tt_device_mcp import server

    (holder,) = telemetry_pod.holders
    assert server._inflight_reader(holder) is False


def test_the_dead_chip_refusal_record_skips_a_root_telemetry_server_in_a_pod(telemetry_pod, monkeypatch):
    from tt_device_mcp import server

    monkeypatch.setattr(server, "enumerate_device_holders", lambda: telemetry_pod)
    monkeypatch.setattr(server, "_read_proc_starttime", lambda pid: "fixed")
    monkeypatch.setattr(server, "current_process", None)
    assert server._note_dead_kill_refused("chip dead", [0]) == []
    assert server._kill_refused_pids == {}
