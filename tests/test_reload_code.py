"""state_update_monitor.reload_code: dropping the loaded modules makes the next import read the disk."""
import asyncio
import importlib
import sys
from pathlib import Path
from unittest.mock import patch
import types
from types import SimpleNamespace

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState, OperationNotAllowed
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant import loader
from homeassistant.helpers import issue_registry as ir, translation

from custom_components import state_update_monitor


def test_forget_code_makes_the_next_import_read_the_disk(tmp_path, monkeypatch):
    pkg = tmp_path / "reloadme"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from .sub import VALUE\n")
    (pkg / "sub.py").write_text("VALUE = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # same-second edits must not hit a stale .pyc
    assert importlib.import_module("reloadme").VALUE == 1
    other = sys.modules.setdefault("reloadme_other", types.ModuleType("reloadme_other"))
    hass = types.SimpleNamespace(data={
        "components": {"reloadme": object(), "reloadme.sensor": object(), "reloadme_other": object()},
        "missing_platforms": {"reloadme.switch": True},
    })

    (pkg / "sub.py").write_text("VALUE = 2\n")
    importlib.invalidate_caches()
    assert importlib.import_module("reloadme").VALUE == 1  # still the loaded copy
    state_update_monitor._forget_code(hass, "reloadme", "reloadme")

    assert importlib.import_module("reloadme").VALUE == 2
    assert hass.data == {"components": {"reloadme_other": hass.data["components"]["reloadme_other"]}, "missing_platforms": {}}
    assert sys.modules.pop("reloadme_other") is other  # a name that only starts the same is left alone


# The rollback, the refusals and the restart guard, driven through the registered action with
# a stand-in for Home Assistant (this suite has no real hass).

PKG = "custom_components.state_update_monitor"
DOMAIN = state_update_monitor.DOMAIN


class FakeConfigEntries:
    """Just enough of hass.config_entries: entries that unload and set up, or are told not to."""

    def __init__(self, *entries):
        self.entries = list(entries)
        self.refuse_unload = {}  # entry_id -> False, an exception, or a callable giving either
        self.setup_states = []  # the states the next setups leave behind, first to last

    def async_entries(self, domain, include_ignore=True, include_disabled=True):
        return list(self.entries)

    async def async_unload(self, entry_id):
        refusal = self.refuse_unload.get(entry_id, True)
        refusal = refusal() if callable(refusal) else refusal
        if isinstance(refusal, Exception):
            raise refusal
        entry = next(e for e in self.entries if e.entry_id == entry_id)
        if refusal:
            entry.state = ConfigEntryState.NOT_LOADED
        return refusal

    async def async_setup(self, entry_id):
        entry = next(e for e in self.entries if e.entry_id == entry_id)
        entry.state = self.setup_states.pop(0) if self.setup_states else ConfigEntryState.LOADED
        return entry.state is ConfigEntryState.LOADED

    def async_get_entry(self, entry_id):
        return next((e for e in self.entries if e.entry_id == entry_id), None)

    async def async_forward_entry_unload(self, entry, platform):
        return True


def _entry(title, entry_id):
    return SimpleNamespace(title=title, entry_id=entry_id, state=ConfigEntryState.LOADED)


class Harness:
    def __init__(self, *entries):
        self.config_entries = FakeConfigEntries(*(entries or (_entry("First", "first"),)))
        self.old_record = object()
        self.new_record = object()
        self.data = {"integrations": {DOMAIN: self.old_record}}
        self.rescan = {DOMAIN: self.new_record}  # what async_get_custom_components finds
        self.invalidated = []
        self.events = []
        self.platforms = list  # called for the platforms the integration has up
        self.bus = SimpleNamespace(async_fire=lambda *a, **k: self.events.append(a[1]))

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    async_add_import_executor_job = async_add_executor_job

    async def call(self):
        await self.handler(SimpleNamespace(context=None))


@pytest.fixture
def harness(monkeypatch):
    """The action registered on a stand-in hass; the real modules and flow handler come back after."""
    saved = {n: m for n, m in sys.modules.items() if n.startswith(PKG)}
    flow = config_entries.HANDLERS.get(DOMAIN)
    hass = Harness()

    def register(_hass, _domain, _service, handler):
        hass.handler = handler

    # The new code imports the real name; the old module's closure uses the one bound at its import.
    monkeypatch.setattr("homeassistant.helpers.service.async_register_admin_service", register)
    monkeypatch.setattr(state_update_monitor, "async_register_admin_service", register)
    monkeypatch.setattr(state_update_monitor, "async_get_platforms", lambda *a: hass.platforms())
    # The new code's final repair sweep needs a registry; this stand-in has none to hold.
    monkeypatch.setattr(ir, "async_get", lambda _hass: SimpleNamespace(issues={}))

    async def get_custom_components(_hass):
        return hass.rescan

    def invalidate(_hass, domains):
        hass.invalidated.append(domains)

    # The new code imports these names fresh, so the real modules are patched too.
    for mod in (state_update_monitor, loader, translation):
        monkeypatch.setattr(mod, "async_get_custom_components", get_custom_components, raising=False)
        monkeypatch.setattr(mod, "async_invalidate_translations", invalidate, raising=False)
    state_update_monitor._register_reload_code(hass)
    yield hass
    monkeypatch.undo()
    for name in [n for n in sys.modules if n.startswith(PKG)]:
        del sys.modules[name]
    sys.modules.update(saved)
    setattr(sys.modules["custom_components"], "state_update_monitor", saved[PKG])
    if flow is None:
        config_entries.HANDLERS.pop(DOMAIN, None)
    else:
        config_entries.HANDLERS[DOMAIN] = flow


def _fail_import_after_flow(*_args):
    """A new code whose config_flow imports (and registers its handler) and then fails."""
    importlib.import_module(f"{PKG}.config_flow")
    raise ImportError("boom")


async def test_reload_fires_an_event_with_both_versions(harness):
    await harness.call()
    version = state_update_monitor._CODE_VERSION
    assert harness.events == [
        {"domain": DOMAIN, "ok": True, "version": version, "previous_version": version, "error": None}
    ]
    assert sys.modules[PKG] is not state_update_monitor


async def test_the_integration_record_is_replaced_and_translations_dropped(harness):
    await harness.call()
    assert harness.data["integrations"][DOMAIN] is harness.new_record
    assert harness.invalidated == [{DOMAIN}]


async def test_the_cached_custom_component_scan_is_dropped_before_rescanning(harness):
    harness.data[loader.DATA_CUSTOM_COMPONENTS] = "stale scan"
    await harness.call()
    assert loader.DATA_CUSTOM_COMPONENTS not in harness.data


async def test_a_domain_missing_from_the_rescan_changes_nothing(harness):
    harness.rescan = {}
    with pytest.raises(HomeAssistantError, match="does not accept the files"):
        await harness.call()
    assert sys.modules[PKG] is state_update_monitor
    assert harness.data["integrations"][DOMAIN] is harness.old_record
    assert harness.invalidated == []


async def test_a_rollback_restores_the_old_integration_record(harness, monkeypatch):
    monkeypatch.setattr(state_update_monitor, "_import_code", _fail_import_after_flow)
    with pytest.raises(HomeAssistantError):
        await harness.call()
    assert harness.data["integrations"][DOMAIN] is harness.old_record


async def test_an_import_error_puts_the_previous_code_back(harness, monkeypatch):
    old_flow = config_entries.HANDLERS.get(DOMAIN)
    real_import = state_update_monitor._import_code
    monkeypatch.setattr(state_update_monitor, "_import_code", _fail_import_after_flow)
    with pytest.raises(HomeAssistantError, match="previous code is running again"):
        await harness.call()

    assert harness.config_entries.entries[0].state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is state_update_monitor
    assert config_entries.HANDLERS.get(DOMAIN) is old_flow
    assert [e["ok"] for e in harness.events] == [False]
    monkeypatch.setattr(state_update_monitor, "_import_code", real_import)
    await harness.call()  # not latched


async def test_a_rollback_removes_a_handler_that_was_not_registered(harness, monkeypatch):
    config_entries.HANDLERS.pop(DOMAIN, None)
    monkeypatch.setattr(state_update_monitor, "_import_code", _fail_import_after_flow)
    with pytest.raises(HomeAssistantError):
        await harness.call()
    assert DOMAIN not in config_entries.HANDLERS


async def test_a_setup_error_puts_the_previous_code_back(harness):
    harness.config_entries.setup_states = [ConfigEntryState.SETUP_ERROR]
    with pytest.raises(HomeAssistantError, match="did not set up"):
        await harness.call()
    assert harness.config_entries.entries[0].state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is state_update_monitor


async def test_a_rollback_sets_a_retrying_entry_up_again_and_reports_one_that_stays_down(harness):
    second = _entry("Second", "second")
    harness.config_entries.entries.append(second)
    # The new code: the first entry errors, the second retries. The old code: the first stays down.
    harness.config_entries.setup_states = [
        ConfigEntryState.SETUP_ERROR,
        ConfigEntryState.SETUP_RETRY,
        ConfigEntryState.SETUP_ERROR,
        ConfigEntryState.SETUP_RETRY,
    ]
    with pytest.raises(HomeAssistantError, match=r"did not set up \['First'\] again either"):
        await harness.call()


async def test_a_syntax_error_unloads_nothing(harness, monkeypatch):
    monkeypatch.setattr(state_update_monitor, "_syntax_error", lambda: "x.py line 3: bad")
    with pytest.raises(HomeAssistantError, match=r"not reloaded: x.py line 3"):
        await harness.call()
    assert harness.config_entries.entries[0].state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is state_update_monitor
    assert [e["ok"] for e in harness.events] == [False]


def test_syntax_error_names_the_file_and_line(tmp_path, monkeypatch):
    (tmp_path / "__init__.py").write_text("x = 1\n")
    monkeypatch.setattr(state_update_monitor, "__file__", str(tmp_path / "__init__.py"))
    assert state_update_monitor._syntax_error() is None
    (tmp_path / "bad.py").write_text("x = 1\ndef (:\n")
    assert state_update_monitor._syntax_error().startswith("bad.py line 2: ")


async def test_overlapping_reloads_are_refused(harness):
    harness.data[f"{DOMAIN}_reloading"] = True  # as while another call imports
    with pytest.raises(HomeAssistantError, match="already reloading"):
        await harness.call()
    assert harness.config_entries.entries[0].state is ConfigEntryState.LOADED


@pytest.mark.parametrize("failure", [False, OperationNotAllowed("nope")])
async def test_a_refused_unload_sets_the_earlier_entries_up_again(harness, failure):
    harness.config_entries.entries.append(_entry("Second", "second"))
    harness.config_entries.refuse_unload["second"] = failure
    with pytest.raises(HomeAssistantError, match="Second did not unload|nope"):
        await harness.call()

    assert harness.config_entries.entries[0].state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is state_update_monitor
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await harness.call()  # latched: the stuck entry may be partly torn down


async def test_a_refused_unload_names_entries_that_stay_down(harness):
    harness.config_entries.entries.append(_entry("Second", "second"))
    harness.config_entries.refuse_unload["second"] = False

    async def setup(entry_id):
        raise RuntimeError("boom")

    harness.config_entries.async_setup = setup
    with pytest.raises(HomeAssistantError, match=r"\['First'\] did not set up again either"):
        await harness.call()


async def test_entities_left_after_an_unload_block_the_swap(harness):
    entry = harness.config_entries.entries[0]
    harness.platforms = lambda: [SimpleNamespace(config_entry=entry, entities={"sensor.x": 1})]
    with pytest.raises(HomeAssistantError, match="left entities behind"):
        await harness.call()
    assert sys.modules[PKG] is state_update_monitor
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await harness.call()


@pytest.mark.parametrize("failure", [False, OperationNotAllowed("nope")])
async def test_a_refused_unload_in_the_rollback_keeps_the_new_code_and_guards(
    harness, monkeypatch, failure
):
    swapped = []

    def fail(*_args):
        swapped.append(True)
        raise ImportError("boom")

    monkeypatch.setattr(state_update_monitor, "_import_code", fail)
    harness.config_entries.refuse_unload["first"] = lambda: failure if swapped else True
    with pytest.raises(HomeAssistantError, match="did not unload, so the previous code was not"):
        await harness.call()

    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await harness.call()  # the guard replaced the candidate's handler


async def test_failed_platform_cleanup_in_the_rollback_keeps_the_new_code(harness):
    entry = harness.config_entries.entries[0]
    leftover = SimpleNamespace(config_entry=entry, domain="sensor", entities={"sensor.x": 1})
    harness.config_entries.setup_states = [ConfigEntryState.SETUP_ERROR]

    async def forward_unload(*_args):
        raise RuntimeError("cannot unload")

    harness.config_entries.async_forward_entry_unload = forward_unload
    # The new code's platform is up once its setup has failed.
    harness.platforms = lambda: [leftover] if entry.state is ConfigEntryState.SETUP_ERROR else []
    with pytest.raises(HomeAssistantError, match="did not unload"):
        await harness.call()
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await harness.call()


async def test_an_entry_removed_during_the_reload_is_skipped(harness):
    other = _entry("Second", "second")
    harness.config_entries.entries.append(other)
    real_setup = harness.config_entries.async_setup

    async def setup(entry_id):
        if entry_id == "first":  # first to be set up: the other goes away meanwhile
            harness.config_entries.entries.remove(other)
        return await real_setup(entry_id)

    harness.config_entries.async_setup = setup
    await harness.call()
    assert harness.config_entries.entries[0].state is ConfigEntryState.LOADED
    assert [e["ok"] for e in harness.events] == [True]


async def test_a_setup_that_raises_after_the_swap_puts_the_previous_code_back(harness):
    real_setup = harness.config_entries.async_setup
    raised = []

    async def setup(entry_id):
        if not raised:  # the new code's setup call
            raised.append(True)
            raise OperationNotAllowed("state changed")
        return await real_setup(entry_id)

    harness.config_entries.async_setup = setup
    with pytest.raises(HomeAssistantError, match="previous code is running again"):
        await harness.call()
    assert sys.modules[PKG] is state_update_monitor
    assert harness.config_entries.entries[0].state is ConfigEntryState.LOADED


# The Marketplace's "Restart required" repair, on a real (bare) hass for the registry and bus.


@pytest.fixture
async def repair_hass(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    await ir.async_load(hass)
    hass.config_entries = FakeConfigEntries(_entry("First", "first"))
    yield hass
    state_update_monitor._stop_listening(hass)
    await hass.async_block_till_done()


def _repair(hass, version, issue_domain=DOMAIN):
    issue_id = f"restart_required_{issue_domain}/{version}"
    ir.async_create_issue(
        hass,
        "marketplace",
        issue_id,
        is_fixable=True,
        issue_domain=issue_domain,
        severity=ir.IssueSeverity.WARNING,
        translation_key="restart_required",
    )
    return issue_id


def _repairs(hass):
    return {i for (d, i) in ir.async_get(hass).issues if d == "marketplace"}


async def test_setup_clears_the_running_versions_repair_and_keeps_others(repair_hass):
    hass = repair_hass
    mine = _repair(hass, state_update_monitor._CODE_VERSION)
    newer = _repair(hass, "99.0.0")
    other = _repair(hass, "99.0.0", issue_domain="someone_else")
    with patch.object(state_update_monitor, "_RUNNING_CODE", "changed"):
        await state_update_monitor._async_setup_entry_done(hass)
    assert _repairs(hass) == {newer, other}
    assert mine not in _repairs(hass)


async def test_an_update_with_no_python_change_clears_its_repair(repair_hass):
    hass = repair_hass
    await state_update_monitor._async_setup_entry_done(hass)
    other = _repair(hass, "99.0.0", issue_domain="someone_else")
    issue = _repair(hass, "99.0.0")
    await hass.async_block_till_done()
    assert _repairs(hass) == {other}
    assert issue not in _repairs(hass)


async def test_a_repair_for_changed_code_waits(repair_hass):
    hass = repair_hass
    with patch.object(state_update_monitor, "_RUNNING_CODE", "changed"):
        await state_update_monitor._async_setup_entry_done(hass)
        issue = _repair(hass, "99.0.0")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


async def test_a_repair_is_left_when_the_code_cannot_be_hashed(repair_hass):
    hass = repair_hass
    with patch.object(state_update_monitor, "_RUNNING_CODE", None):
        await state_update_monitor._async_setup_entry_done(hass)
        issue = _repair(hass, "99.0.0")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


def test_code_signature_is_none_when_a_file_cannot_be_read():
    with patch.object(Path, "read_bytes", side_effect=OSError):
        assert state_update_monitor._code_signature() is None


async def test_one_listener_and_it_goes_with_the_last_entry(repair_hass):
    hass = repair_hass
    await state_update_monitor._async_setup_entry_done(hass)
    data = hass.data[f"{DOMAIN}_hot_reload"]
    unsub = data["unsub"]
    await state_update_monitor._async_setup_entry_done(hass)  # a second entry
    assert data["unsub"] is unsub
    first = hass.config_entries.entries[0]
    state_update_monitor._unload_entry_done(hass, _entry("Other", "other"))  # first still loaded
    assert "unsub" in data
    first.state = ConfigEntryState.NOT_LOADED
    state_update_monitor._unload_entry_done(hass, first)
    assert "unsub" not in data


@pytest.mark.parametrize("text", ["{", "[]"])
def test_an_unreadable_manifest_gives_no_signature(text):
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        return text if self.name == "manifest.json" else real(self, *args, **kwargs)

    with patch.object(Path, "read_text", read_text):
        assert state_update_monitor._code_signature() is None
        assert state_update_monitor._requirements() is None


async def test_a_repair_raised_during_the_check_is_not_cleared(repair_hass):
    hass = repair_hass
    await state_update_monitor._async_setup_entry_done(hass)
    with patch.object(state_update_monitor, "_RUNNING_CODE", "changed"):
        first = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    late = []
    real = hass.async_add_executor_job

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        late.append(_repair(hass, "9.9.9"))  # raised while the check ran
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await state_update_monitor._async_clear_if_same_code(hass)
    assert _repairs(hass) == set(late)
    assert first not in _repairs(hass)


async def test_changed_requirements_leave_the_restart_repair(repair_hass):
    hass = repair_hass
    await state_update_monitor._async_setup_entry_done(hass)
    with patch.object(state_update_monitor, "_requirements", lambda: ["some-new-package==1.0"]):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    assert waiting in _repairs(hass)


async def test_a_check_started_before_a_reload_does_not_clear_during_it(repair_hass):
    hass = repair_hass
    await state_update_monitor._async_setup_entry_done(hass)
    with patch.object(state_update_monitor, "_RUNNING_CODE", "changed"):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    real = hass.async_add_executor_job

    def job(func, *args):
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        hass.data[f"{DOMAIN}_reloading"] = True  # a reload begins while the check runs
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await state_update_monitor._async_clear_if_same_code(hass)
    assert waiting in _repairs(hass)
    assert hass.data[f"{DOMAIN}_hot_reload"].pop("recheck")


async def test_a_repair_raised_during_a_reload_is_left_to_its_final_check(repair_hass):
    hass = repair_hass
    await state_update_monitor._async_setup_entry_done(hass)
    hass.data[f"{DOMAIN}_reloading"] = True
    waiting = _repair(hass, "1.0.1")
    await hass.async_block_till_done()
    assert waiting in _repairs(hass)
    hass.data.pop(f"{DOMAIN}_reloading")
    await state_update_monitor._async_clear_if_same_code(hass)
    assert waiting not in _repairs(hass)


async def test_a_rollback_does_not_clear_repairs_but_a_reload_does(harness, monkeypatch):
    cleared = []
    real_import = state_update_monitor._import_code
    monkeypatch.setattr(state_update_monitor, "_clear_restart_repairs", lambda *a, **k: cleared.append(1))
    monkeypatch.setattr(state_update_monitor, "_import_code", _fail_import_after_flow)
    with pytest.raises(HomeAssistantError):
        await harness.call()
    assert cleared == []
    monkeypatch.setattr(state_update_monitor, "_import_code", real_import)
    await harness.call()  # the new module's own sweep runs against the stand-in registry
    assert harness.data.get(f"{DOMAIN}_hot_reload", {}).get("sweeping") is None
