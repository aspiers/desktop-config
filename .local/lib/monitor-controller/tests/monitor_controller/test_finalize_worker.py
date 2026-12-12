"""Exact proof, ordering, cancellation, and command contracts for finalization."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Final
from uuid import UUID

import pytest
from worker_evidence import saved_edid, write_sysfs_connectors

from monitor_controller.desktop.layout import DisplayScreenSnapshot
from monitor_controller.desktop.panel import (
    PanelEvidenceError,
    PanelHealth,
    PanelReadinessError,
)
from monitor_controller.desktop.plan_codec import (
    AtomicPlanStore,
    DesktopPlanBundle,
    KeyboardDisposition,
    PanelIntent,
    PlannedTopology,
    hash_plan_bundle,
)
from monitor_controller.desktop.planner import (
    DesktopDisplaySnapshot,
    FilesystemDesktopPlanningInputSource,
    build_desktop_plan,
)
from monitor_controller.desktop.tray import (
    StableTray,
    StatusNotifierState,
    TrayReadinessError,
    TrayState,
    wait_for_stable_tray,
)
from monitor_controller.invariants import PROFILE_STABILITY_MS
from monitor_controller.model import (
    ActionId,
    ActionKind,
    ActionLifecycle,
    ControllerInstanceId,
    EventGeneration,
    FinalizeDesktop,
    ObservationKey,
    OutputMapping,
    PlanningInputKey,
    RawEvidenceSource,
    RequestPlan,
    TransitionId,
    TransitionKey,
)
from monitor_controller.observer.drm import ReadOnlyTree, RootedSysfsReader, sample_drm
from monitor_controller.observer.evidence import TextCommandEvidence
from monitor_controller.observer.topology import derive_canonical_topology
from monitor_controller.observer.xrandr import sample_xrandr
from monitor_controller.runtime.dispatcher import WorkerRequestContext
from monitor_controller.runtime.systemd import (
    SystemdDispatcher,
    SystemdSupervisor,
    escape_unit_instance,
)
from monitor_controller.runtime.transactions import (
    ExpectedTopology,
    ImmutableTransactionError,
    TransactionRequest,
    TransactionStore,
)
from monitor_controller.shadow import ShadowDesktopContextSource, load_saved_profiles
from monitor_controller.workers import finalize as finalize_module
from monitor_controller.workers.common import (
    CANCELLED_EXIT_STATUS,
    STALE_EXIT_STATUS,
    WorkerExecution,
    WorkerStartup,
    WorkerStartupError,
    validate_worker_startup,
    write_worker_result,
)
from monitor_controller.workers.finalize import (
    ADVANTAGE_360_ADDRESS,
    ApplyFluxboxConfiguration,
    ApplyKeyboardIntent,
    ApplyWindowLayout,
    BluetoothctlConnectionProbe,
    CaptureTrayDiagnostics,
    DeferredCancellation,
    FileSystemdFinalizationFence,
    FinalizationFence,
    FinalizeCommandResult,
    FinalizeCommands,
    FinalizeOperation,
    RestartFluxbox,
    RestartFluxboxInPlace,
    RestartNmApplet,
    RestartXfcePanel,
    ScheduleNmAppletRetry,
    SubprocessFinalizeCommands,
    WaitForFluxbox,
    execute_finalization,
    run_nm_applet_retry,
)

_REPO = next(
    parent for parent in Path(__file__).parents if (parent / ".fluxbox").is_dir()
)
_FIXTURES = Path(__file__).parent / "fixtures"
_XRANDR = _FIXTURES / "xrandr"
_EDID = _FIXTURES / "edid"
_PROFILE = "celtic+Samsung-Odyssey-G75F"
_LAYOUT = "celtic+ultrawide"
_INSTANCE = ControllerInstanceId(UUID("12345678-1234-5678-1234-567812345678"))
_PLAN_ACTION = ActionId(_INSTANCE, ActionKind.PLAN, 1)
_PREPARE_ACTION = ActionId(_INSTANCE, ActionKind.PREPARATION, 2)
_FINALIZE_ACTION = ActionId(_INSTANCE, ActionKind.FINALIZATION, 3)
_TRANSITION = TransitionId(_INSTANCE, 1)
_PREPARE_UNIT = f"monitor-prepare@{_PREPARE_ACTION.value}.service"
_FINALIZE_UNIT = f"monitor-finalize@{_FINALIZE_ACTION.value}.service"
_MAPPING = (
    OutputMapping("DisplayPort-1", "DisplayPort-9"),
    OutputMapping("eDP-1", "eDP"),
)
_EXPECTED_FLUXBOX_STATE: Final = (
    "8000x2160;DisplayPort-9=5120x2160+2880+0:primary,eDP=2880x1920+0+0:secondary"
)
_EXPECTED_OPERATIONS: Final = (
    ApplyFluxboxConfiguration,
    ApplyKeyboardIntent,
    RestartFluxboxInPlace,
    ApplyWindowLayout,
    RestartNmApplet,
    CaptureTrayDiagnostics,
)
_EXPECTED_FULL_FALLBACK_OPERATIONS: Final = (
    ApplyFluxboxConfiguration,
    ApplyKeyboardIntent,
    RestartFluxboxInPlace,
    RestartFluxbox,
    ApplyWindowLayout,
    RestartNmApplet,
    CaptureTrayDiagnostics,
)
_EXPECTED_PANEL_FALLBACK_OPERATIONS: Final = (
    ApplyFluxboxConfiguration,
    ApplyKeyboardIntent,
    RestartFluxboxInPlace,
    RestartXfcePanel,
    ApplyWindowLayout,
    RestartNmApplet,
    CaptureTrayDiagnostics,
)
_EXPECTED_FULL_AND_PANEL_FALLBACK_OPERATIONS: Final = (
    ApplyFluxboxConfiguration,
    ApplyKeyboardIntent,
    RestartFluxboxInPlace,
    RestartFluxbox,
    RestartXfcePanel,
    ApplyWindowLayout,
    RestartNmApplet,
    CaptureTrayDiagnostics,
)


def _saved_edid(output: str) -> bytes:
    return saved_edid(
        _REPO / ".config" / "autorandr" / _PROFILE / "setup",
        output,
        wildcard_fill="00" * 32,
    )


def _sysfs_tree(root: Path) -> Path:
    return write_sysfs_connectors(
        root,
        (
            ("card0-eDP-1", 73, _saved_edid("eDP-1")),
            ("card0-DP-3", 91, _saved_edid("DisplayPort-1")),
        ),
    )


class _FakeCommands:
    def __init__(  # noqa: PLR0913
        self,
        *,
        on_apply: Callable[[int, FinalizeOperation], None] | None = None,
        tray_ready: bool = True,
        nm_applet_item_current: bool = False,
        nm_applet_probe_error: bool = False,
        panel_healthy: bool = True,
        initial_panel_observed_pids: tuple[int, ...] = (2394373,),
        replacement_panel_ready: bool = True,
        post_reconfigure_panel_ready: bool = True,
        post_reconfigure_panel_pid: int = 2394373,
        independent_panel_pids: tuple[int, ...] = (2394373,),
        panel_process_error: bool = False,
        in_place_restart_status: int = 0,
        in_place_restart_timed_out: bool = False,
        fluxbox_restart_status: int = 0,
        fluxbox_readiness_status: int = 0,
        panel_restart_status: int = 0,
        window_layout_status: int = 0,
        on_panel_read: Callable[[str], None] | None = None,
    ) -> None:
        self.query_text = (_XRANDR / "samsung.query").read_text(encoding="utf-8")
        self.properties_text = (_XRANDR / "samsung.props").read_text(encoding="utf-8")
        self.on_apply = on_apply
        self.tray_ready = tray_ready
        self.nm_applet_item_current = nm_applet_item_current
        self.nm_applet_probe_error = nm_applet_probe_error
        self.panel_healthy = panel_healthy
        self.initial_panel_observed_pids = initial_panel_observed_pids
        self.replacement_panel_ready = replacement_panel_ready
        self.post_reconfigure_panel_ready = post_reconfigure_panel_ready
        self.post_reconfigure_panel_pid = post_reconfigure_panel_pid
        self.independent_panel_pids = independent_panel_pids
        self.panel_process_error = panel_process_error
        self.on_panel_read = on_panel_read
        self.in_place_restart_status = in_place_restart_status
        self.in_place_restart_timed_out = in_place_restart_timed_out
        self.fluxbox_restart_status = fluxbox_restart_status
        self.fluxbox_readiness_status = fluxbox_readiness_status
        self.panel_restart_status = panel_restart_status
        self.window_layout_status = window_layout_status
        self.read_calls: list[tuple[str, ...]] = []
        self.operations: list[FinalizeOperation] = []
        self.panel_checks = 0
        self.post_reconfigure_panel_waits = 0
        self.replacement_panel_waits = 0
        self.exact_panel_exclusions: list[tuple[int, ...]] = []
        self.panel_process_checks = 0
        self.tray_waits = 0
        self.nm_applet_item_waits = 0

    def query(self) -> TextCommandEvidence:
        self.read_calls.append(("xrandr", "--query"))
        return TextCommandEvidence(
            RawEvidenceSource.XRANDR_QUERY,
            "fixture:samsung.query",
            self.query_text,
        )

    def properties(self) -> TextCommandEvidence:
        self.read_calls.append(("xrandr", "--props"))
        return TextCommandEvidence(
            RawEvidenceSource.XRANDR_PROPERTIES,
            "fixture:samsung.props",
            self.properties_text,
        )

    def apply(self, operation: FinalizeOperation) -> FinalizeCommandResult:
        self.operations.append(operation)
        if self.on_apply is not None:
            self.on_apply(len(self.operations), operation)
        if isinstance(operation, RestartFluxboxInPlace):
            return FinalizeCommandResult(
                self.in_place_restart_status,
                timed_out=self.in_place_restart_timed_out,
            )
        if isinstance(operation, RestartFluxbox):
            status = self.fluxbox_restart_status or self.fluxbox_readiness_status
            return FinalizeCommandResult(status)
        if isinstance(operation, WaitForFluxbox):
            return FinalizeCommandResult(self.fluxbox_readiness_status)
        if isinstance(operation, RestartXfcePanel):
            return FinalizeCommandResult(self.panel_restart_status)
        if isinstance(operation, ApplyWindowLayout):
            return FinalizeCommandResult(self.window_layout_status)
        return FinalizeCommandResult(0)

    def check_panel_health(
        self,
        panels: tuple[PanelIntent, ...],
        screens: tuple[DisplayScreenSnapshot, ...],
    ) -> PanelHealth:
        del panels, screens
        self.panel_checks += 1
        initial = self.panel_checks == 1
        label = "initial" if initial else "post-reconfigure-sample"
        observed_pids = (
            self.initial_panel_observed_pids
            if initial
            else (self.post_reconfigure_panel_pid,)
        )
        if self.on_panel_read is not None:
            self.on_panel_read(label)
        healthy = self.panel_healthy
        return PanelHealth(
            healthy=healthy,
            reason="injected panel mismatch" if not healthy else "exact",
            observed_pids=observed_pids,
            common_pid=observed_pids[0] if len(observed_pids) == 1 else None,
            diagnostic=(
                f'{{"observed":"injected-{label}-panel"}}' if not healthy else ""
            ),
        )

    def wait_for_exact_panel(
        self,
        panels: tuple[PanelIntent, ...],
        screens: tuple[DisplayScreenSnapshot, ...],
        excluded_pids: tuple[int, ...] = (),
    ) -> PanelHealth:
        del panels, screens
        self.exact_panel_exclusions.append(excluded_pids)
        replacement = bool(excluded_pids)
        if replacement:
            self.replacement_panel_waits += 1
            ready = self.replacement_panel_ready
            label = "replacement"
            pid = 551475
        else:
            self.post_reconfigure_panel_waits += 1
            ready = self.post_reconfigure_panel_ready
            label = "post-reconfigure"
            pid = self.post_reconfigure_panel_pid
        if self.on_panel_read is not None:
            self.on_panel_read(label)
        health = PanelHealth(
            healthy=ready,
            reason=f"{label} {'exact' if ready else 'mismatch'}",
            observed_pids=(pid,),
            common_pid=pid,
            diagnostic=(
                f'{{"observed":"injected-{label}-panel"}}' if not ready else ""
            ),
        )
        if not ready:
            message = f"injected {label} timeout"
            raise PanelReadinessError(message, health)
        return health

    def panel_process_pids(self) -> tuple[int, ...]:
        self.panel_process_checks += 1
        if self.on_panel_read is not None:
            self.on_panel_read("process-enumeration")
        if self.panel_process_error:
            message = "injected procfs failure"
            raise PanelEvidenceError(message)
        return self.independent_panel_pids

    def wait_for_stable_tray(self) -> StableTray:
        self.tray_waits += 1
        if not self.tray_ready:
            message = "injected missing tray selection or wrapper"
            raise TrayReadinessError(message)
        return StableTray(TrayState(0x1234, (99,)), 6)

    def wait_for_nm_applet_item(self) -> StatusNotifierState:
        self.nm_applet_item_waits += 1
        if self.nm_applet_probe_error:
            message = "injected StatusNotifier probe bug"
            raise RuntimeError(message)
        return StatusNotifierState(
            watcher_pid=99,
            nm_applet_registered=self.nm_applet_item_current,
            wrapper_pids=(99,),
        )


class _Fence:
    def __init__(self, generation: int = 43, *, mutator: bool = False) -> None:
        self.generation = EventGeneration(generation)
        self.mutator = mutator
        self.generation_checks = 0
        self.mutator_checks = 0

    def current_event_generation(self) -> EventGeneration:
        self.generation_checks += 1
        return self.generation

    def assert_no_other_mutator(self, request: TransactionRequest) -> None:
        del request
        self.mutator_checks += 1
        if self.mutator:
            message = "injected overlapping mutator"
            raise WorkerStartupError(message)


def _plan(
    tree: ReadOnlyTree,
    commands: _FakeCommands,
) -> tuple[DesktopPlanBundle, ExpectedTopology]:
    topology = derive_canonical_topology(sample_drm(tree), sample_xrandr(commands))
    commands.read_calls.clear()
    display = DesktopDisplaySnapshot(
        physical_epoch=7,
        physical_token=topology.physical_token,
        admitted_event_generation=EventGeneration(41),
        observation_key=ObservationKey("admitted-samsung-desktop"),
        topology=PlannedTopology(
            topology.kernel_connected_outputs,
            topology.kernel_external_outputs,
            topology.x_connected_outputs,
            topology.x_active_outputs,
        ),
        screens=(
            DisplayScreenSnapshot(
                output="eDP",
                width=2880,
                height=1920,
                x=0,
                y=0,
                width_mm=286,
                height_mm=191,
                primary=False,
            ),
            DisplayScreenSnapshot(
                output="DisplayPort-9",
                width=5120,
                height=2160,
                x=2880,
                y=0,
                width_mm=1480,
                height_mm=620,
                primary=True,
            ),
        ),
    )
    source = FilesystemDesktopPlanningInputSource(
        root=_REPO,
        display=display,
        context=ShadowDesktopContextSource(host_name="celtic"),
    )
    profile = next(
        item
        for item in load_saved_profiles(_REPO / ".config" / "autorandr")
        if item.name == _PROFILE
    )
    key = PlanningInputKey(
        7,
        _PROFILE,
        _LAYOUT,
        display.observation_key,
        _MAPPING,
        display.topology.x_active_outputs,
        source.planning_configuration_hashes(profile.name, profile.layout),
    )
    bundle = build_desktop_plan(
        source.load(RequestPlan(_PLAN_ACTION, _TRANSITION, key, _PROFILE))
    )
    source.close()
    expected = ExpectedTopology(
        topology.kernel_connected_outputs,
        topology.kernel_external_outputs,
        topology.x_connected_outputs,
        topology.x_active_outputs,
    )
    return bundle, expected


def _startup(
    tmp_path: Path,
    tree: ReadOnlyTree,
    commands: _FakeCommands,
    *,
    proof_duration_ms: int = 10_000,
    mutate_final: Callable[[TransactionRequest], TransactionRequest] | None = None,
) -> tuple[WorkerStartup, TransactionStore, AtomicPlanStore, DesktopPlanBundle]:
    bundle, expected = _plan(tree, commands)
    plan_store = AtomicPlanStore(tmp_path / "plans")
    plan_hash = plan_store.stage(_PLAN_ACTION, bundle)
    transition_key = TransitionKey(f"7|{_PROFILE}|admitted-samsung-desktop")
    store = TransactionStore(tmp_path / "transactions")
    preparation = store.create_request(
        TransactionRequest(
            action_id=_PREPARE_ACTION,
            action_kind=ActionKind.PREPARATION,
            unit_name=_PREPARE_UNIT,
            physical_epoch=7,
            physical_token=bundle.plan.guards.physical_token,
            admitted_event_generation=EventGeneration(42),
            observation_key=bundle.plan.guards.observation_key,
            output_mapping=_MAPPING,
            expected_topology=expected,
            profile=_PROFILE,
            layout=_LAYOUT,
            transition_id=_TRANSITION,
            transition_key=transition_key,
            plan_hash=plan_hash,
            payload=(
                ("allow_temporary_edid_absence", True),
                ("planning_action_id", _PLAN_ACTION.value),
            ),
        )
    )
    store.claim_submission(preparation.action_id)
    preparation_startup = validate_worker_startup(
        transaction_root=store.root,
        action_id_text=preparation.action_id.value,
        unit_name=preparation.unit_name,
        expected_kind=ActionKind.PREPARATION,
    )
    write_worker_result(
        preparation_startup,
        execution=WorkerExecution(ActionLifecycle.COMPLETED, 0, "prepared exact plan"),
        started_monotonic_ms=1,
        finished_monotonic_ms=2,
    )
    finalization = TransactionRequest(
        action_id=_FINALIZE_ACTION,
        action_kind=ActionKind.FINALIZATION,
        unit_name=_FINALIZE_UNIT,
        physical_epoch=7,
        physical_token=bundle.plan.guards.physical_token,
        admitted_event_generation=EventGeneration(43),
        observation_key=bundle.plan.guards.observation_key,
        output_mapping=_MAPPING,
        expected_topology=expected,
        profile=_PROFILE,
        layout=_LAYOUT,
        transition_id=_TRANSITION,
        transition_key=transition_key,
        plan_hash=plan_hash,
        payload=(
            ("planning_action_id", _PLAN_ACTION.value),
            ("preparation_action_id", _PREPARE_ACTION.value),
            ("proof_duration_ms", proof_duration_ms),
        ),
    )
    if mutate_final is not None:
        finalization = mutate_final(finalization)
    finalization = store.create_request(finalization)
    store.claim_submission(finalization.action_id)
    startup = validate_worker_startup(
        transaction_root=store.root,
        action_id_text=finalization.action_id.value,
        unit_name=finalization.unit_name,
        expected_kind=ActionKind.FINALIZATION,
    )
    commands.read_calls.clear()
    return startup, store, plan_store, bundle


def _execute(  # noqa: PLR0913, PLR0917
    startup: WorkerStartup,
    plan_store: AtomicPlanStore,
    tree: ReadOnlyTree,
    commands: FinalizeCommands,
    fence: FinalizationFence,
    cancellation: DeferredCancellation | None = None,
) -> int:
    return execute_finalization(
        startup,
        plan_store=plan_store,
        drm_tree=tree,
        commands=commands,
        fence=fence,
        cancellation=DeferredCancellation() if cancellation is None else cancellation,
    )


@pytest.mark.parametrize(
    ("units", "error"),
    [
        ({_FINALIZE_UNIT: "activating", _PREPARE_UNIT: "failed"}, None),
        ({_FINALIZE_UNIT: "activating", _PREPARE_UNIT: "active"}, "remains active"),
        ({_FINALIZE_UNIT: "activating", _PREPARE_UNIT: "novel"}, "unknown manager"),
        ({_PREPARE_UNIT: "failed"}, "finalizer unit is not active"),
        ({_FINALIZE_UNIT: "inactive"}, "finalizer unit is not active"),
        (None, "cannot query"),
    ],
)
def test_mutator_fence_asks_the_manager_once_however_many_actions_ran(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    units: dict[str, str] | None,
    error: str | None,
) -> None:
    """One process per past action cost 6 s a relayout after five days up."""
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    startup, _store, _plans, _bundle = _startup(tmp_path, tree, _FakeCommands())
    calls: list[tuple[str, ...]] = []

    def systemctl(
        command: tuple[str, ...], **_options: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if units is None:
            raise subprocess.CalledProcessError(1, command)
        listing = "".join(
            f"{unit} loaded {state} dead Keyed worker\n"
            for unit, state in units.items()
        )
        return subprocess.CompletedProcess(command, 0, listing, "")

    monkeypatch.setattr(finalize_module.subprocess, "run", systemctl)
    fence = FileSystemdFinalizationFence(
        generation_file=tmp_path / "event-generation", environment={}
    )

    if error is None:
        fence.assert_no_other_mutator(startup.request)
    else:
        with pytest.raises(WorkerStartupError, match=error):
            fence.assert_no_other_mutator(startup.request)

    assert len(calls) == 1
    for kind in ("probe", "apply", "prepare", "finalize"):
        assert f"monitor-{kind}@*.service" in calls[0]


def test_healthy_panel_requires_in_place_restart_and_skips_panel_restart(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands()
    startup, store, plan_store, bundle = _startup(tmp_path, tree, commands)
    fence = _Fence()

    assert _execute(startup, plan_store, tree, commands, fence) == 0

    assert tuple(type(item) for item in commands.operations) == _EXPECTED_OPERATIONS
    assert "FLUXBOX_HEALTH_DECISION" in caplog.text
    assert "result=restart mode=in-place" in caplog.text
    assert "PANEL_HEALTH_DECISION" in caplog.text
    assert caplog.text.count("result=skip") == 1
    assert commands.panel_checks == 1
    assert commands.post_reconfigure_panel_waits == 1
    assert commands.replacement_panel_waits == 0
    assert commands.tray_waits == 1
    restart_operation = commands.operations[2]
    assert isinstance(restart_operation, RestartFluxboxInPlace)
    assert restart_operation.expected_xrandr_state == _EXPECTED_FLUXBOX_STATE
    window_operation = commands.operations[3]
    assert isinstance(window_operation, ApplyWindowLayout)
    assert json.loads(window_operation.content) == [
        {
            "commands": list(item.commands),
            "map_command": item.map_command,
            "matcher": item.matcher,
        }
        for item in bundle.plan.resolved_layout.window_actions
    ]
    assert fence.generation_checks == fence.mutator_checks
    result = store.read_result(_FINALIZE_ACTION)
    assert result.outcome is ActionLifecycle.COMPLETED
    assert result.plan_hash == hash_plan_bundle(bundle)
    assert "awaiting observation" in result.detail


def test_panel_still_unhealthy_after_fluxbox_restart_is_replaced(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        panel_healthy=False,
        post_reconfigure_panel_ready=False,
    )
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0

    operation_types = tuple(type(item) for item in commands.operations)
    assert operation_types == _EXPECTED_PANEL_FALLBACK_OPERATIONS
    assert commands.panel_checks == 1
    assert commands.post_reconfigure_panel_waits == 1
    assert commands.replacement_panel_waits == 1
    assert commands.panel_process_checks == 1
    assert commands.exact_panel_exclusions == [(), (2394373,)]
    assert 'evidence={"observed":"injected-post-reconfigure-panel"}' in caplog.text
    assert RestartFluxbox not in operation_types
    assert operation_types.index(RestartFluxboxInPlace) < operation_types.index(
        RestartXfcePanel
    )
    assert operation_types.index(RestartXfcePanel) < operation_types.index(
        ApplyWindowLayout
    )


def test_independent_process_pid_is_excluded_when_initial_health_observes_none(
    tmp_path: Path,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        panel_healthy=False,
        post_reconfigure_panel_ready=False,
        initial_panel_observed_pids=(),
        independent_panel_pids=(2394373,),
    )
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert commands.panel_process_checks == 1
    assert commands.exact_panel_exclusions == [(), (2394373,)]


def test_untrusted_process_enumeration_fails_closed_before_panel_restart(
    tmp_path: Path,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        panel_healthy=False,
        post_reconfigure_panel_ready=False,
        panel_process_error=True,
    )
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 70
    assert RestartXfcePanel not in tuple(type(item) for item in commands.operations)
    result = store.read_result(_FINALIZE_ACTION)
    assert result.outcome is ActionLifecycle.FAILED
    assert "cannot prove pre-restart panel PIDs" in result.detail


@pytest.mark.parametrize(
    ("health_status", "timed_out"),
    [(13, False), (124, True)],
)
def test_in_place_restart_failure_uses_full_recovery_but_skips_healthy_panel(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    health_status: int,
    *,
    timed_out: bool,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        in_place_restart_status=health_status,
        in_place_restart_timed_out=timed_out,
        post_reconfigure_panel_pid=777777,
    )
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert tuple(type(item) for item in commands.operations) == (
        _EXPECTED_FULL_FALLBACK_OPERATIONS
    )
    assert commands.post_reconfigure_panel_waits == 1
    assert commands.replacement_panel_waits == 0
    assert commands.exact_panel_exclusions == [()]
    assert "result=fallback reason=in-place-" in caplog.text
    assert "PANEL_HEALTH_DECISION" in caplog.text
    assert "result=skip" in caplog.text


def test_full_fluxbox_fallback_keeps_panel_recovery_independent(
    tmp_path: Path,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        in_place_restart_status=15,
        post_reconfigure_panel_ready=False,
        post_reconfigure_panel_pid=777777,
        independent_panel_pids=(888888,),
    )
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert tuple(type(item) for item in commands.operations) == (
        _EXPECTED_FULL_AND_PANEL_FALLBACK_OPERATIONS
    )
    assert commands.post_reconfigure_panel_waits == 1
    assert commands.replacement_panel_waits == 1
    assert commands.panel_process_checks == 1
    assert commands.exact_panel_exclusions == [(), (777777, 888888, 2394373)]


def test_post_fluxbox_panel_timeout_selects_panel_repair(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        post_reconfigure_panel_ready=False,
        post_reconfigure_panel_pid=777777,
    )
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert tuple(type(item) for item in commands.operations) == (
        _EXPECTED_PANEL_FALLBACK_OPERATIONS
    )
    assert commands.post_reconfigure_panel_waits == 1
    assert commands.replacement_panel_waits == 1
    assert commands.exact_panel_exclusions == [(), (777777, 2394373)]
    assert 'evidence={"observed":"injected-post-reconfigure-panel"}' in caplog.text
    assert "result=skip" not in caplog.text


@pytest.mark.parametrize(
    ("settings", "expected_status", "expected_operations"),
    [
        (
            {"in_place_restart_status": 13, "fluxbox_restart_status": 8},
            8,
            _EXPECTED_FULL_FALLBACK_OPERATIONS[:4],
        ),
        (
            {"in_place_restart_status": 13, "fluxbox_readiness_status": 11},
            11,
            _EXPECTED_FULL_FALLBACK_OPERATIONS[:4],
        ),
        (
            {"post_reconfigure_panel_ready": False, "panel_restart_status": 12},
            12,
            _EXPECTED_PANEL_FALLBACK_OPERATIONS[:4],
        ),
        (
            {
                "post_reconfigure_panel_ready": False,
                "replacement_panel_ready": False,
            },
            70,
            _EXPECTED_PANEL_FALLBACK_OPERATIONS[:4],
        ),
    ],
)
def test_recovery_failure_stops_before_later_mutations(
    tmp_path: Path,
    settings: dict[str, object],
    expected_status: int,
    expected_operations: tuple[type[object], ...],
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(**settings)  # type: ignore[arg-type]
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == expected_status
    assert tuple(type(item) for item in commands.operations) == expected_operations
    assert ApplyWindowLayout not in expected_operations
    assert store.read_result(_FINALIZE_ACTION).outcome is not ActionLifecycle.COMPLETED


def test_window_layout_failure_runs_later_steps_then_fails(tmp_path: Path) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(window_layout_status=1)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 1
    operations = [type(item) for item in commands.operations]
    assert operations.index(ApplyWindowLayout) < operations.index(
        CaptureTrayDiagnostics
    )
    assert store.read_result(_FINALIZE_ACTION).outcome is ActionLifecycle.FAILED


@pytest.mark.parametrize(
    "read_boundary",
    ["initial", "post-reconfigure", "process-enumeration", "replacement"],
)
def test_topology_change_after_panel_read_stops_before_next_mutation(
    tmp_path: Path,
    read_boundary: str,
) -> None:
    root = _sysfs_tree(tmp_path / "sysfs")
    tree = RootedSysfsReader(root)

    def disconnect(boundary: str) -> None:
        if boundary == read_boundary:
            root.joinpath("card0-DP-3", "status").write_text(
                "disconnected\n", encoding="ascii"
            )

    commands = _FakeCommands(
        post_reconfigure_panel_ready=read_boundary
        not in {"process-enumeration", "replacement"},
        on_panel_read=disconnect,
    )
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == STALE_EXIT_STATUS
    operation_types = tuple(type(item) for item in commands.operations)
    if read_boundary == "initial":
        assert RestartFluxboxInPlace not in operation_types
    elif read_boundary in {"post-reconfigure", "process-enumeration"}:
        assert operation_types[-1] is RestartFluxboxInPlace
    else:
        assert operation_types[-1] is RestartXfcePanel
    assert store.read_result(_FINALIZE_ACTION).detail.startswith("STALE:")


@pytest.mark.parametrize(
    "read_boundary",
    ["initial", "post-reconfigure", "process-enumeration", "replacement"],
)
def test_cancel_after_panel_read_wins_before_next_mutation(
    tmp_path: Path,
    read_boundary: str,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        post_reconfigure_panel_ready=read_boundary
        not in {"process-enumeration", "replacement"}
    )
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    def cancel(boundary: str) -> None:
        if boundary == read_boundary:
            store.create_stop_intent(_FINALIZE_ACTION, ActionLifecycle.CANCELLED)

    commands.on_panel_read = cancel

    assert _execute(startup, plan_store, tree, commands, _Fence()) == (
        CANCELLED_EXIT_STATUS
    )
    operation_types = tuple(type(item) for item in commands.operations)
    if read_boundary == "initial":
        assert RestartFluxboxInPlace not in operation_types
    elif read_boundary in {"post-reconfigure", "process-enumeration"}:
        assert operation_types[-1] is RestartFluxboxInPlace
    else:
        assert operation_types[-1] is RestartXfcePanel
    assert store.read_result(_FINALIZE_ACTION).outcome is ActionLifecycle.CANCELLED


def test_cancel_during_panel_restart_wins_after_atomic_step(tmp_path: Path) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(post_reconfigure_panel_ready=False)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    def cancel(_index: int, operation: FinalizeOperation) -> None:
        if isinstance(operation, RestartXfcePanel):
            store.create_stop_intent(_FINALIZE_ACTION, ActionLifecycle.CANCELLED)

    commands.on_apply = cancel

    assert _execute(startup, plan_store, tree, commands, _Fence()) == (
        CANCELLED_EXIT_STATUS
    )
    assert isinstance(commands.operations[-1], RestartXfcePanel)
    assert store.read_result(_FINALIZE_ACTION).outcome is ActionLifecycle.CANCELLED


def test_topology_change_during_in_place_restart_prevents_full_recovery(
    tmp_path: Path,
) -> None:
    root = _sysfs_tree(tmp_path / "sysfs")
    tree = RootedSysfsReader(root)

    def disconnect(_index: int, operation: FinalizeOperation) -> None:
        if isinstance(operation, RestartFluxboxInPlace):
            root.joinpath("card0-DP-3", "status").write_text(
                "disconnected\n", encoding="ascii"
            )

    commands = _FakeCommands(on_apply=disconnect, in_place_restart_status=13)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == (
        STALE_EXIT_STATUS
    )
    assert tuple(type(item) for item in commands.operations) == (
        ApplyFluxboxConfiguration,
        ApplyKeyboardIntent,
        RestartFluxboxInPlace,
    )
    assert store.read_result(_FINALIZE_ACTION).detail.startswith("STALE:")


@pytest.mark.parametrize(
    ("case", "expected_detail"),
    [
        ("short-proof", "continuous stability proof"),
        ("generation", "event-generation"),
        ("mutator", "mutator"),
        ("transition", "transition guards"),
    ],
)
def test_proof_plan_event_mutator_and_transition_guards_fail_before_mutation(
    tmp_path: Path,
    case: str,
    expected_detail: str,
) -> None:
    root = _sysfs_tree(tmp_path / "sysfs")
    tree = RootedSysfsReader(root)
    commands = _FakeCommands()
    mutate: Callable[[TransactionRequest], TransactionRequest] | None = None
    if case == "transition":

        def change_transition(request: TransactionRequest) -> TransactionRequest:
            return replace(request, transition_key=TransitionKey("wrong"))

        mutate = change_transition
    startup, store, plan_store, _bundle = _startup(
        tmp_path,
        tree,
        commands,
        proof_duration_ms=(
            PROFILE_STABILITY_MS - 1 if case == "short-proof" else PROFILE_STABILITY_MS
        ),
        mutate_final=mutate,
    )
    fence = _Fence(
        generation=44 if case == "generation" else 43,
        mutator=case == "mutator",
    )

    assert _execute(startup, plan_store, tree, commands, fence) == STALE_EXIT_STATUS
    assert commands.operations == []
    assert expected_detail in store.read_result(_FINALIZE_ACTION).detail


def test_topology_contradiction_between_actions_stops_before_next_mutation(
    tmp_path: Path,
) -> None:
    root = _sysfs_tree(tmp_path / "sysfs")
    tree = RootedSysfsReader(root)

    def disconnect(_index: int, _operation: FinalizeOperation) -> None:
        root.joinpath("card0-DP-3", "status").write_text(
            "disconnected\n", encoding="ascii"
        )

    commands = _FakeCommands(on_apply=disconnect)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == STALE_EXIT_STATUS
    assert len(commands.operations) == 1
    assert store.read_result(_FINALIZE_ACTION).detail.startswith("STALE:")


def test_identity_contradiction_between_actions_stops_before_next_mutation(
    tmp_path: Path,
) -> None:
    root = _sysfs_tree(tmp_path / "sysfs")
    tree = RootedSysfsReader(root)

    def substitute_edid(_index: int, _operation: FinalizeOperation) -> None:
        replacement = bytes.fromhex(
            (_EDID / "valid-base.hex").read_text(encoding="ascii")
        )
        root.joinpath("card0-DP-3", "edid").write_bytes(replacement)

    commands = _FakeCommands(on_apply=substitute_edid)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == STALE_EXIT_STATUS
    assert len(commands.operations) == 1
    assert "identity" in store.read_result(_FINALIZE_ACTION).detail


def test_registered_nm_applet_item_skips_tray_wait_and_applet_restart(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # nm-applet --indicator re-registers with a new watcher on its own, so a
    # registered item on the live panel's systray needs no restart.
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(nm_applet_item_current=True)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert tuple(type(item) for item in commands.operations) == (
        *_EXPECTED_OPERATIONS[:4],
        CaptureTrayDiagnostics,
    )
    assert commands.nm_applet_item_waits == 1
    assert commands.tray_waits == 0
    assert "NM_APPLET_DECISION" in caplog.text
    assert (
        "result=skip panel_restarted=no watcher=99 wrappers=99 nm_applet_item=yes"
        in caplog.text
    )
    assert store.read_result(_FINALIZE_ACTION).outcome is ActionLifecycle.COMPLETED


def test_missing_nm_applet_item_falls_back_to_tray_wait_and_restart(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(nm_applet_item_current=False)
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert tuple(type(item) for item in commands.operations) == _EXPECTED_OPERATIONS
    assert commands.tray_waits == 1
    assert (
        "result=restart panel_restarted=no watcher=99 wrappers=99 nm_applet_item=no"
        in caplog.text
    )


def test_restarted_panel_proves_stable_tray_before_skipping_applet_restart(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The outgoing systray wrapper can still list the item right after a
    # panel restart, so the stable-tray proof must come first.
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        panel_healthy=False,
        post_reconfigure_panel_ready=False,
        nm_applet_item_current=True,
    )
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    operation_types = tuple(type(item) for item in commands.operations)
    assert RestartXfcePanel in operation_types
    assert RestartNmApplet not in operation_types
    assert commands.tray_waits == 1
    assert commands.nm_applet_item_waits == 1
    assert "result=skip panel_restarted=yes" in caplog.text


def test_restarted_panel_without_stable_tray_defers_applet_unprobed(
    tmp_path: Path,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(
        panel_healthy=False,
        post_reconfigure_panel_ready=False,
        nm_applet_item_current=True,
        tray_ready=False,
    )
    startup, _store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    operation_types = tuple(type(item) for item in commands.operations)
    assert ScheduleNmAppletRetry in operation_types
    assert RestartNmApplet not in operation_types
    assert commands.nm_applet_item_waits == 0


def test_failing_status_notifier_probe_falls_back_to_applet_restart(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(nm_applet_probe_error=True)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert tuple(type(item) for item in commands.operations) == _EXPECTED_OPERATIONS
    assert "injected StatusNotifier probe bug" in caplog.text
    assert "result=restart panel_restarted=no probe=failed" in caplog.text
    assert store.read_result(_FINALIZE_ACTION).outcome is ActionLifecycle.COMPLETED


def test_missing_stable_tray_defers_nm_applet_without_failing_finalization(
    tmp_path: Path,
) -> None:
    # A systray wrapper crash left no tray for 31s after the 19:42 restart;
    # the layout was already applied, so only the applet restart may wait.
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(tray_ready=False)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    assert tuple(type(item) for item in commands.operations) == (
        *_EXPECTED_OPERATIONS[:4],
        ScheduleNmAppletRetry,
        CaptureTrayDiagnostics,
    )
    assert store.read_result(_FINALIZE_ACTION).outcome is ActionLifecycle.COMPLETED


class _RetryTrayProbe:
    def __init__(self, state: TrayState) -> None:
        self.state = state

    def sample(self) -> TrayState:
        return self.state


class _RetryRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def run(
        self,
        arguments: tuple[str, ...],
        *,
        environment: Mapping[str, str],
    ) -> FinalizeCommandResult:
        del environment
        self.calls.append(arguments)
        return FinalizeCommandResult(0)


def _fast_tray_wait(
    sample: Callable[[], TrayState], *, timeout_seconds: float
) -> StableTray:
    return wait_for_stable_tray(
        sample, timeout_seconds=timeout_seconds, interval_seconds=0.001
    )


@pytest.mark.parametrize(
    ("state", "expected_status", "expected_calls"),
    [
        (
            TrayState(0x1234, (99,)),
            0,
            [("systemctl", "--user", "restart", "nm-applet.service")],
        ),
        (TrayState(0x1234, ()), 69, []),
    ],
)
def test_nm_applet_retry_restarts_only_once_tray_settles(
    monkeypatch: pytest.MonkeyPatch,
    state: TrayState,
    expected_status: int,
    expected_calls: list[tuple[str, ...]],
) -> None:
    runner = _RetryRunner()
    monkeypatch.setattr(finalize_module, "TrayProbe", lambda: _RetryTrayProbe(state))
    monkeypatch.setattr(finalize_module, "SubprocessFinalizeLeafRunner", lambda: runner)
    monkeypatch.setattr(finalize_module, "wait_for_stable_tray", _fast_tray_wait)

    assert run_nm_applet_retry(tray_timeout_seconds=1.0) == expected_status
    assert runner.calls == expected_calls


def test_durable_cancel_arriving_during_atomic_restart_is_reported_after_step(
    tmp_path: Path,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands(in_place_restart_status=13)
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)

    def cancel_on_fluxbox(_index: int, operation: FinalizeOperation) -> None:
        if isinstance(operation, RestartFluxbox):
            store.create_stop_intent(_FINALIZE_ACTION, ActionLifecycle.CANCELLED)

    commands.on_apply = cancel_on_fluxbox

    assert _execute(startup, plan_store, tree, commands, _Fence()) == (
        CANCELLED_EXIT_STATUS
    )
    assert (
        tuple(type(item) for item in commands.operations)
        == (_EXPECTED_FULL_FALLBACK_OPERATIONS[:4])
    )
    assert isinstance(commands.operations[-1], RestartFluxbox)
    assert store.read_result(_FINALIZE_ACTION).outcome is ActionLifecycle.CANCELLED


def test_late_terminal_result_cannot_replace_success(tmp_path: Path) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    commands = _FakeCommands()
    startup, store, plan_store, _bundle = _startup(tmp_path, tree, commands)
    assert _execute(startup, plan_store, tree, commands, _Fence()) == 0
    first = store.read_result(_FINALIZE_ACTION)

    with pytest.raises(ImmutableTransactionError):
        write_worker_result(
            startup,
            execution=WorkerExecution(ActionLifecycle.CANCELLED, 143, "late cancel"),
            started_monotonic_ms=3,
            finished_monotonic_ms=4,
        )
    assert store.read_result(_FINALIZE_ACTION) == first


def test_dispatcher_binds_finalization_to_preparation_and_proof(
    tmp_path: Path,
) -> None:
    store = TransactionStore(tmp_path / "transactions")
    dispatcher = SystemdDispatcher(
        store,
        SystemdSupervisor(systemctl=Path("/harmless/systemctl")),
    )
    effect = FinalizeDesktop(
        _FINALIZE_ACTION,
        _TRANSITION,
        TransitionKey("transition"),
        _PROFILE,
        hash_plan_bundle(
            _plan(
                RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs")),
                _FakeCommands(),
            )[0]
        ),
        EventGeneration(43),
        ObservationKey("observation"),
    )
    context = WorkerRequestContext(
        physical_epoch=7,
        physical_token=_plan(RootedSysfsReader(tmp_path / "sysfs"), _FakeCommands())[
            0
        ].plan.guards.physical_token,
        output_mapping=_MAPPING,
        expected_topology=ExpectedTopology(
            ("DisplayPort-9", "eDP"),
            ("DisplayPort-9",),
            ("DisplayPort-9", "eDP"),
            ("DisplayPort-9", "eDP"),
        ),
        layout=_LAYOUT,
        planning_action_id=_PLAN_ACTION,
        preparation_action_id=_PREPARE_ACTION,
        proof_duration_ms=10_000,
    )

    prepared = asyncio.run(dispatcher.write_request(effect, context))
    request = store.read_request(prepared.action_id)

    assert request.payload == (
        ("planning_action_id", _PLAN_ACTION.value),
        ("preparation_action_id", _PREPARE_ACTION.value),
        ("proof_duration_ms", 10_000),
    )


class _CaptureRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
        self.window_payload: object | None = None

    def run(
        self,
        arguments: tuple[str, ...],
        *,
        environment: Mapping[str, str],
        timeout_seconds: float = 120.0,
    ) -> FinalizeCommandResult:
        del timeout_seconds
        self.calls.append((arguments, dict(environment)))
        if "--resolved-actions" in arguments:
            path = Path(arguments[arguments.index("--resolved-actions") + 1])
            self.window_payload = json.loads(path.read_bytes())
        return FinalizeCommandResult(0)


def test_production_adapter_uses_only_exact_leaves_and_separate_units(
    tmp_path: Path,
) -> None:
    tree = RootedSysfsReader(_sysfs_tree(tmp_path / "sysfs"))
    fake = _FakeCommands()
    startup, _store, _plan_store, bundle = _startup(tmp_path, tree, fake)
    capture = _CaptureRunner()
    commands = SubprocessFinalizeCommands(
        home_root=tmp_path / "home",
        leaf_root=_REPO / "bin",
        work_root=tmp_path / "work",
        leaf_runner=capture,
        tray_probe=None,
        keyboard_probe=_FakeKeyboardProbe(verdict=True),
        base_environment={
            "DISPLAY": ":harmless",
            "HOME": "/attacker",
            "LD_PRELOAD": "/attacker/preload",
            "PATH": "/attacker/bin",
            "PYTHONPATH": "/attacker/python",
            "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        },
    )
    for action in bundle.plan.finalize_actions:
        operation = {
            0: ApplyFluxboxConfiguration(
                *(
                    next(
                        item.content
                        for item in bundle.artifacts
                        if item.relative_path == path
                    )
                    for path in (
                        bundle.plan.fluxbox.rendered_keys_artifact,
                        bundle.plan.fluxbox.rendered_apps_artifact,
                    )
                )
            ),
            1: ApplyKeyboardIntent(bundle.plan.keyboard.disposition),
            2: RestartFluxboxInPlace(_EXPECTED_FLUXBOX_STATE),
            3: RestartXfcePanel(_FINALIZE_ACTION),
            4: ApplyWindowLayout(
                next(
                    item.content
                    for item in bundle.artifacts
                    if item.relative_path == bundle.plan.windows.actions_artifact
                )
            ),
            5: RestartNmApplet(),
            6: CaptureTrayDiagnostics(_FINALIZE_ACTION),
        }[action.sequence - 1]
        assert commands.apply(operation).exit_status == 0
    assert commands.apply(RestartFluxbox(_EXPECTED_FLUXBOX_STATE)).exit_status == 0
    assert commands.apply(ScheduleNmAppletRetry()).exit_status == 0
    assert commands.apply(WaitForFluxbox(_EXPECTED_FLUXBOX_STATE)).exit_status == 0

    joined = "\0".join(
        argument for call, _environment in capture.calls for argument in call
    )
    assert "setup-monitor" not in joined
    assert "--resolved-actions" in joined
    assert "get-layout" not in joined
    assert "fluxbox-restart" in joined
    assert any(
        call[-5:]
        == (
            str(_REPO / "bin" / "run-with-local-X-display"),
            str(_REPO / "bin" / "fluxbox-restart"),
            "--require-recorded-unit",
            "--expected-xrandr-state",
            _EXPECTED_FLUXBOX_STATE,
        )
        for call, _environment in capture.calls
    )
    assert "fluxbox-health-check" in joined
    health_calls = [
        call
        for call, _environment in capture.calls
        if "fluxbox-health-check" in "\0".join(call)
    ]
    assert health_calls == [
        (
            str(_REPO / "bin" / "run-with-local-X-display"),
            str(_REPO / "bin" / "fluxbox-health-check"),
            "restart",
            _EXPECTED_FLUXBOX_STATE,
        ),
        (
            str(_REPO / "bin" / "run-with-local-X-display"),
            str(_REPO / "bin" / "fluxbox-health-check"),
            "wait",
            _EXPECTED_FLUXBOX_STATE,
        ),
    ]
    escaped_instance = escape_unit_instance(_FINALIZE_ACTION.value)
    # Unescaped dashes unescape to '/' in %I, mangling the action ID the
    # worker receives (dc-ocx); the escaped form must round-trip.
    assert "\\x2d" in escaped_instance
    assert f"monitor-panel-restart@{escaped_instance}.service" in joined
    assert "nm-applet.service" in joined
    assert "monitor-nm-applet-retry.service" in joined
    assert f"monitor-tray-diagnostics@{escaped_instance}.service" in joined
    assert capture.window_payload is not None
    assert (tmp_path / "home" / ".fluxbox" / "keys").is_file()
    assert (tmp_path / "home" / ".fluxbox" / "apps").is_file()
    for _arguments, environment in capture.calls:
        assert environment["HOME"] == str(tmp_path / "home")
        assert environment["PATH"].startswith(f"{_REPO / 'bin'}:")
        assert "LD_PRELOAD" not in environment
        assert "PYTHONPATH" not in environment
    assert startup.request.action_kind is ActionKind.FINALIZATION


class _FakeKeyboardProbe:
    """Injectable connection verdict, recording probed addresses."""

    def __init__(self, *, verdict: bool | None) -> None:
        self.verdict = verdict
        self.addresses: list[str] = []

    def connected(self, address: str) -> bool | None:
        self.addresses.append(address)
        return self.verdict


def _keyboard_commands(
    tmp_path: Path,
    *,
    verdict: bool | None,
) -> tuple[SubprocessFinalizeCommands, _CaptureRunner, _FakeKeyboardProbe]:
    capture = _CaptureRunner()
    probe = _FakeKeyboardProbe(verdict=verdict)
    commands = SubprocessFinalizeCommands(
        home_root=tmp_path / "home",
        leaf_root=_REPO / "bin",
        work_root=tmp_path / "work",
        leaf_runner=capture,
        tray_probe=None,
        keyboard_probe=probe,
        base_environment={
            "DISPLAY": ":harmless",
            "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        },
    )
    return commands, capture, probe


@pytest.mark.parametrize(
    ("disposition", "verdict", "expected_command"),
    [
        (KeyboardDisposition.DISCONNECT_ADVANTAGE_360, True, "disconnect"),
        (KeyboardDisposition.DISCONNECT_ADVANTAGE_360, False, None),
        (KeyboardDisposition.DISCONNECT_ADVANTAGE_360, None, None),
        (KeyboardDisposition.CONNECT_ADVANTAGE_360, True, None),
        (KeyboardDisposition.CONNECT_ADVANTAGE_360, False, "connect"),
        (KeyboardDisposition.CONNECT_ADVANTAGE_360, None, None),
    ],
)
def test_keyboard_intent_converges_instead_of_replaying_commands(
    tmp_path: Path,
    disposition: KeyboardDisposition,
    verdict: bool | None,
    expected_command: str | None,
) -> None:
    """An end state that already holds is success, not a bluetoothctl failure.

    `bluetoothctl disconnect` exits 1 for a device that is not connected,
    which failed the first live unplug's finalization (dc-2in); a device
    bluez does not know is a no-op in both directions, matching the legacy
    best-effort semantics.
    """
    commands, capture, probe = _keyboard_commands(tmp_path, verdict=verdict)
    result = commands.apply(ApplyKeyboardIntent(disposition))
    assert result.exit_status == 0
    assert probe.addresses == [ADVANTAGE_360_ADDRESS]
    if expected_command is None:
        assert capture.calls == []
    else:
        assert [call for call, _environment in capture.calls] == [
            ("bluetoothctl", expected_command, ADVANTAGE_360_ADDRESS)
        ]


def test_unchanged_keyboard_intent_never_probes(tmp_path: Path) -> None:
    """No planned change means no bluez traffic at all."""
    commands, capture, probe = _keyboard_commands(tmp_path, verdict=True)
    result = commands.apply(ApplyKeyboardIntent(KeyboardDisposition.UNCHANGED))
    assert result.exit_status == 0
    assert probe.addresses == []
    assert capture.calls == []


def test_bluetoothctl_probe_parses_connection_state(tmp_path: Path) -> None:
    """The production probe reads real bluetoothctl output shapes."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    executable = fake_bin / "bluetoothctl"
    environment = {"PATH": f"{fake_bin}:/usr/bin:/bin"}
    probe = BluetoothctlConnectionProbe(environment=environment)

    executable.write_text("#!/bin/sh\nprintf 'Device X\\n\\tConnected: yes\\n'\n")
    executable.chmod(0o700)
    assert probe.connected("AA:BB") is True

    executable.write_text("#!/bin/sh\nprintf 'Device X\\n\\tConnected: no\\n'\n")
    assert probe.connected("AA:BB") is False

    executable.write_text("#!/bin/sh\necho 'Device AA:BB not available' >&2\nexit 1\n")
    assert probe.connected("AA:BB") is None
