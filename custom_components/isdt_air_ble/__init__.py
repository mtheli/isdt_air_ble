"""The ISDT Air BLE integration."""

import logging

from homeassistant.components.bluetooth import async_last_service_info
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.event import async_track_device_registry_updated_event
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_BIND_UUID,
    CONF_MODEL_ID,
    CONF_PHANTOM_DEBOUNCE,
    CONF_PHANTOM_SUSTAIN,
    CONF_PHANTOM_THRESHOLD,
    CONF_COMMAND_INTERVAL,
    DEFAULT_PHANTOM_DEBOUNCE,
    DEFAULT_PHANTOM_SUSTAIN,
    DEFAULT_PHANTOM_THRESHOLD,
    DEFAULT_COMMAND_INTERVAL,
    DOMAIN,
    DeviceType,
    ISDT_MANUFACTURER_ID,
    detect_model_from_mfg_data,
    is_battair_entry,
    model_id_from_mfg_data,
    get_channel_count,
    get_device_type,
    cell_voltages_enabled_by_default,
    is_cell_voltage_unique_id,
    is_stale_charger_unique_id,
    is_sub_device_identifier,
    should_inherit_area,
)
from .battair import BATTAIR_MANUFACTURER_ID, decode_advert, default_title, legacy_title
from .battair_coordinator import BattAirCoordinator
from .capture_service import async_register_capture_service
from .coordinator import ISDTDataUpdateCoordinator
from .frontend import (
    async_ensure_card_resource,
    async_register_card,
    async_remove_card_resource,
)
from .helpers import async_get_own_device

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.TIME,
    Platform.UPDATE,
]
BATTAIR_PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the component (once per run, independent of entries)."""
    # Serve the bundled Lovelace card on every dashboard.
    await async_register_card(hass)
    async_register_capture_service(hass)
    return True


def _platforms(entry: ConfigEntry) -> list[Platform]:
    return BATTAIR_PLATFORMS if is_battair_entry(entry) else PLATFORMS


@callback
def _async_fix_battair_title(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Rename entries that v0.15.0-beta.1 titled from the whole advertised name.

    It kept four characters after the 16-byte name field, so 'BattAir-2s-900-1'
    became 'BattAir-2s-900-10002' and unnamed packs became 'BattAir 0001'. Only
    titles that still match that old default are changed.
    """
    address = entry.data["address"]
    info = async_last_service_info(hass, address, connectable=False)
    if info is None:
        return
    advert = decode_advert(info.manufacturer_data.get(BATTAIR_MANUFACTURER_ID))
    old = legacy_title(advert, address, info.name)
    new = default_title(advert, address, info.name)
    if old != new and entry.title == old:
        _LOGGER.info("Renaming BattAir entry %s from '%s' to '%s'", address, old, new)
        hass.config_entries.async_update_entry(entry, title=new)


async def _async_setup_battair_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a BattAir pack or plugin: advertisements only, no connection."""
    _async_fix_battair_title(hass, entry)
    coordinator = BattAirCoordinator(hass, entry.data["address"])
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, BATTAIR_PLATFORMS)
    entry.async_on_unload(coordinator.async_start())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ISDT Air BLE from a config entry."""
    if is_battair_entry(entry):
        return await _async_setup_battair_entry(hass, entry)

    # Removing the last entry deletes the card's Lovelace resource, so a
    # later re-add must restore it without a restart.
    await async_ensure_card_resource(hass)

    address = entry.data["address"]
    model = entry.data.get("model", "C4 Air")

    # Re-detect model from the cached BLE manufacturer data on every load.
    # Early Air 8 setups were misidentified as "C4 Air" because the device
    # model ID 01030000 used to be mapped there. This silently migrates
    # affected entries without forcing the user to delete & re-add.
    mfr_data = _mfg_data_from_cache(hass, address)
    detected_model = detect_model_from_mfg_data(mfr_data)
    if detected_model and detected_model != model:
        _LOGGER.warning(
            "Re-detected device at %s as '%s' (was '%s') — updating config entry",
            address, detected_model, model,
        )
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "model": detected_model},
        )
        model = detected_model

    # The manufacturer's model code goes into the device registry. A
    # connected device does not advertise, so keep the last one seen.
    model_id = model_id_from_mfg_data(mfr_data)
    if model_id and model_id != entry.data.get(CONF_MODEL_ID):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MODEL_ID: model_id},
        )
    model_id = entry.data.get(CONF_MODEL_ID)

    command_interval = entry.options.get(
        CONF_COMMAND_INTERVAL, DEFAULT_COMMAND_INTERVAL
    )
    phantom_threshold = entry.options.get(
        CONF_PHANTOM_THRESHOLD, DEFAULT_PHANTOM_THRESHOLD
    )
    phantom_debounce = entry.options.get(
        CONF_PHANTOM_DEBOUNCE, DEFAULT_PHANTOM_DEBOUNCE
    )
    phantom_sustain = entry.options.get(
        CONF_PHANTOM_SUSTAIN, DEFAULT_PHANTOM_SUSTAIN
    )

    # Persistent bind UUID — generate once and store in entry data so the
    # device recognizes us across HA restarts.
    bind_uuid_hex = entry.data.get(CONF_BIND_UUID)
    if bind_uuid_hex:
        bind_uuid = bytes.fromhex(bind_uuid_hex)
    else:
        import uuid as _uuid
        bind_uuid = _uuid.uuid4().bytes
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_BIND_UUID: bind_uuid.hex()},
        )

    coordinator = ISDTDataUpdateCoordinator(
        hass,
        address,
        model,
        bind_uuid=bind_uuid,
        command_interval_ms=command_interval,
        model_id=model_id,
        phantom_threshold=phantom_threshold,
        phantom_debounce=phantom_debounce,
        phantom_sustain=phantom_sustain,
    )

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    _async_cleanup_stale_registry(hass, entry, address, model)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _async_link_sub_devices(hass, entry, address)
    _async_setup_area_inheritance(hass, entry, address)

    # Start persistent connection loop in the background
    coordinator.start_live_monitoring()

    return True


@callback
def _async_link_sub_devices(
    hass: HomeAssistant, entry: ConfigEntry, address: str
) -> None:
    """Hang the slot and port sub-devices under the main device.

    DeviceInfo(via_device=…) is deprecated since HA 2026.8 and its replacement,
    via_device_id, needs the parent's registry id — which the entities cannot
    know when they are built. The devices exist once the platforms are set up,
    so the link is made here instead. Only an unset link is filled, so a
    sub-device the user re-parented keeps its parent.
    """
    dev_reg = dr.async_get(hass)
    main_device = async_get_own_device(dev_reg, address, entry.entry_id)
    if main_device is None:
        _LOGGER.debug(
            "ISDT device %s not in registry, sub-devices left unlinked", address
        )
        return
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if device.id == main_device.id or device.via_device_id is not None:
            continue
        if any(
            domain == DOMAIN and is_sub_device_identifier(identifier, address)
            for domain, identifier in device.identifiers
        ):
            dev_reg.async_update_device(device.id, via_device_id=main_device.id)


@callback
def _async_setup_area_inheritance(
    hass: HomeAssistant, entry: ConfigEntry, address: str
) -> None:
    """Keep slot/port sub-devices in the same area as the main device.

    Every slot and every output port is its own device (linked to the main
    device via ``via_device``) so its sensors group nicely — but Home
    Assistant then asks for an area per device, up to nine times on an
    A8 Air and six times on a Power 200. Areas are not inherited along
    ``via_device``, so without this the user assigns the same area over
    and over.

    Applied once at setup and again whenever the main device is moved to
    a different area. A sub-device the user placed somewhere else on
    purpose keeps its own area — only ones with no area at all, or ones
    still sitting in the main device's previous area, follow along.
    """
    _async_inherit_area(hass, entry, address)

    dev_reg = dr.async_get(hass)
    main_device = async_get_own_device(dev_reg, address, entry.entry_id)
    if main_device is None:
        return

    @callback
    def _main_device_updated(
        event: Event[dr.EventDeviceRegistryUpdatedData],
    ) -> None:
        """Propagate an area change on the main device to the sub-devices."""
        if event.data["action"] != "update":
            return
        changes = event.data["changes"]
        if "area_id" not in changes:
            return
        _async_inherit_area(hass, entry, address, previous_area=changes["area_id"])

    entry.async_on_unload(
        async_track_device_registry_updated_event(
            hass, main_device.id, _main_device_updated
        )
    )


@callback
def _async_inherit_area(
    hass: HomeAssistant,
    entry: ConfigEntry,
    address: str,
    previous_area: str | None = None,
) -> None:
    """Copy the main device's area to sub-devices that should follow it.

    ``previous_area`` is the area the main device was in before it moved;
    sub-devices still sitting there are considered inherited and are moved
    along. Passing ``None`` (the setup case) only fills sub-devices that
    have no area yet.

    Home Assistant cannot tell "never assigned" apart from "deliberately
    cleared", so a sub-device whose area the user removes by hand gets the
    main device's area back on the next reload.
    """
    dev_reg = dr.async_get(hass)
    main_device = async_get_own_device(dev_reg, address, entry.entry_id)
    if main_device is None or main_device.area_id is None:
        return

    area_id = main_device.area_id
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if device.id == main_device.id:
            continue
        if not should_inherit_area(device.area_id, area_id, previous_area):
            continue
        _LOGGER.debug(
            "Inheriting area %s from main device for sub-device %s",
            area_id,
            device.name,
        )
        dev_reg.async_update_device(device.id, area_id=area_id)


def _async_cleanup_stale_registry(
    hass: HomeAssistant, entry: ConfigEntry, address: str, model: str
) -> None:
    """Remove registry ghosts left behind by earlier model (mis)detection.

    Before a device's model was known — or supported at all — setup fell
    back to a generic 6-channel charger profile and registered entities
    (notably the cell-voltage sensors) that the real device never provides.
    Entity-registry entries outlive the code that created them, so prune
    anything the current model cannot have.

    Cell-voltage sensors of the balance chargers were disabled by default
    before v0.16.2, and a new default never reaches an existing registry
    entry. Entries the integration disabled are enabled here, before the
    platforms load; entries the user disabled stay disabled. HA reloads
    the entry once afterwards because disabled_by changed.

    This also applies to adapters: a Power 200 added before its model was
    supported went through the same charger fallback, so charger-style
    channel/slot ghosts are pruned there too (channel_count 0 = the model
    has no charger channels at all).
    """
    channel_count = (
        get_channel_count(model)
        if get_device_type(model) == DeviceType.CHARGER
        else 0
    )

    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if is_stale_charger_unique_id(
            entity.unique_id, address, model, channel_count
        ):
            _LOGGER.debug(
                "Removing stale entity %s (unique_id=%s) not provided by %s",
                entity.entity_id,
                entity.unique_id,
                model,
            )
            ent_reg.async_remove(entity.entity_id)
        elif (
            entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            and cell_voltages_enabled_by_default(model)
            and is_cell_voltage_unique_id(entity.unique_id, address)
        ):
            _LOGGER.debug("Enabling cell voltage entity %s", entity.entity_id)
            ent_reg.async_update_entity(entity.entity_id, disabled_by=None)

    # Slot sub-devices beyond the model's slot count (their entities were
    # just removed above, but empty devices linger in the registry).
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        for domain, identifier in device.identifiers:
            if domain != DOMAIN or not identifier.startswith(f"{address}_slot"):
                continue
            slot_str = identifier.removeprefix(f"{address}_slot")
            if slot_str.isdigit() and int(slot_str) > channel_count:
                _LOGGER.debug(
                    "Removing stale slot device %s (%s)", device.name, identifier
                )
                dev_reg.async_remove_device(device.id)


def _mfg_data_from_cache(hass: HomeAssistant, address: str) -> bytes | None:
    """Return the ISDT manufacturer data from cached BLE advertisements."""
    service_info = async_last_service_info(hass, address, connectable=True)
    if service_info is None:
        return None
    return service_info.manufacturer_data.get(ISDT_MANUFACTURER_ID)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, _platforms(entry)
    )

    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        if not is_battair_entry(entry):
            await coordinator.async_shutdown()

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the card's Lovelace resource when the last entry is removed.

    Disabled entries count as remaining: they still need the card once they
    are enabled again. Without any entry the resource would 404 once the
    integration no longer serves the static path.
    """
    remaining = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id and not is_battair_entry(other)
    ]
    if not remaining:
        await async_remove_card_resource(hass)
