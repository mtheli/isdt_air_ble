"""Cell-voltage sensors on the balance chargers are enabled by default.

Before, they were disabled by default on every model, and the card's
pack tile stayed empty on the K2 Air (issue #3). A new default does not
reach existing registry entries, so setup enables the entries the
integration disabled. Entries the user disabled stay disabled.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.helpers import entity_registry as er

from isdt_air_ble.const import (
    cell_voltages_enabled_by_default,
    detect_model_from_mfg_data,
    is_cell_voltage_unique_id,
)

ADDRESS = "AA:BB:CC:DD:EE:01"
INIT = Path(__file__).resolve().parent.parent / "custom_components" / "isdt_air_ble" / "__init__.py"


def _load_setup_module():
    # Load __init__.py as a plain submodule of the stub package from
    # conftest, so its relative imports resolve without running it as the
    # package itself.
    name = "isdt_air_ble._setup_under_test"
    loader = importlib.machinery.SourceFileLoader(name, str(INIT))
    spec = importlib.util.spec_from_loader(name, loader, is_package=False)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeEntityRegistry:
    def __init__(self, entries):
        self.entries = {e.entity_id: e for e in entries}
        self.removed = []
        self.updated = {}

    def async_remove(self, entity_id):
        self.removed.append(entity_id)

    def async_update_entity(self, entity_id, **changes):
        self.updated[entity_id] = changes


class _FakeDeviceRegistry:
    pass


def _entry(entity_id, unique_id, disabled_by=None):
    return SimpleNamespace(entity_id=entity_id, unique_id=unique_id, disabled_by=disabled_by)


def _run_cleanup(monkeypatch, model, entries):
    setup = _load_setup_module()
    ent_reg = _FakeEntityRegistry(entries)
    monkeypatch.setattr(setup.er, "async_get", lambda hass: ent_reg)
    monkeypatch.setattr(
        setup.er, "async_entries_for_config_entry", lambda reg, entry_id: list(reg.entries.values())
    )
    monkeypatch.setattr(setup.dr, "async_get", lambda hass: _FakeDeviceRegistry())
    monkeypatch.setattr(setup.dr, "async_entries_for_config_entry", lambda reg, entry_id: [])
    setup._async_cleanup_stale_registry(None, SimpleNamespace(entry_id="e1"), ADDRESS, model)
    return ent_reg


@pytest.mark.parametrize("model", ["Air 8", "K2 Air", "K4"])
def test_balance_chargers_enable_by_default(model):
    assert cell_voltages_enabled_by_default(model)


@pytest.mark.parametrize("model", ["C4 Air", "A8 Air", "NP2 Air", "X16", "608PD"])
def test_other_models_keep_cells_disabled_by_default(model):
    assert not cell_voltages_enabled_by_default(model)


def test_cell_unique_id_matcher():
    assert is_cell_voltage_unique_id(f"{ADDRESS}_ch0_cell0", ADDRESS)
    assert is_cell_voltage_unique_id(f"{ADDRESS}_ch1_cell15", ADDRESS)
    assert not is_cell_voltage_unique_id(f"{ADDRESS}_ch0_output_voltage", ADDRESS)
    assert not is_cell_voltage_unique_id(f"AA:BB:CC:DD:EE:02_ch0_cell0", ADDRESS)


def test_k2air_integration_disabled_cells_get_enabled(monkeypatch):
    integ = er.RegistryEntryDisabler.INTEGRATION
    user = er.RegistryEntryDisabler.USER
    reg = _run_cleanup(
        monkeypatch,
        "K2 Air",
        [
            _entry("sensor.ch1_cell_1", f"{ADDRESS}_ch0_cell0", integ),
            _entry("sensor.ch2_cell_2", f"{ADDRESS}_ch1_cell1", integ),
            _entry("sensor.ch1_cell_3", f"{ADDRESS}_ch0_cell2", user),
            _entry("sensor.ch1_cell_4", f"{ADDRESS}_ch0_cell3", None),
            _entry("sensor.ch1_rssi", f"{ADDRESS}_ch0_rssi", integ),
        ],
    )
    assert reg.updated == {
        "sensor.ch1_cell_1": {"disabled_by": None},
        "sensor.ch2_cell_2": {"disabled_by": None},
    }
    assert reg.removed == []


def test_c4air_cells_removed_not_enabled(monkeypatch):
    integ = er.RegistryEntryDisabler.INTEGRATION
    reg = _run_cleanup(
        monkeypatch,
        "C4 Air",
        [_entry(f"sensor.slot{ch}_cell_1", f"{ADDRESS}_ch{ch}_cell0", integ) for ch in range(6)],
    )
    assert len(reg.removed) == 6
    assert reg.updated == {}


def test_untested_model_cells_kept_disabled(monkeypatch):
    integ = er.RegistryEntryDisabler.INTEGRATION
    reg = _run_cleanup(
        monkeypatch, "X16", [_entry("sensor.cell_1", f"{ADDRESS}_ch0_cell0", integ)]
    )
    assert reg.removed == []
    assert reg.updated == {}


def test_embedded_air8_name_maps_to_air_8():
    mfg = b"\xaf\xfa\x55\x55\x55\x55" + b"Air8\x00"
    assert detect_model_from_mfg_data(mfg) == "Air 8"
