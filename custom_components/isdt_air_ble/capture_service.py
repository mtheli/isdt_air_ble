"""The capture action: record a device's protocol traffic into a file."""

from __future__ import annotations

from datetime import datetime
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.loader import async_get_integration

from .capture import DEFAULT_DURATION, MAX_DURATION, MIN_DURATION
from .const import DOMAIN
from .coordinator import CaptureBusy, ISDTDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

SERVICE_CAPTURE = "capture"
ATTR_DEVICE_ID = "device_id"
ATTR_DURATION = "duration"
ATTR_LABEL = "label"

CAPTURE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_DURATION, default=DEFAULT_DURATION): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_DURATION, max=MAX_DURATION)
        ),
        vol.Optional(ATTR_LABEL, default=""): cv.string,
    }
)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def _coordinators(hass: HomeAssistant) -> dict[str, ISDTDataUpdateCoordinator]:
    """Connected-protocol devices by entry_id (BattAir packs only broadcast)."""
    return {
        entry_id: coord
        for entry_id, coord in hass.data.get(DOMAIN, {}).items()
        if isinstance(coord, ISDTDataUpdateCoordinator)
    }


def _pick_coordinator(
    hass: HomeAssistant, device_id: str | None
) -> ISDTDataUpdateCoordinator:
    coordinators = _coordinators(hass)
    if device_id:
        device = dr.async_get(hass).async_get(device_id)
        if device is not None:
            for entry_id in device.config_entries:
                if entry_id in coordinators:
                    return coordinators[entry_id]
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="capture_unknown_device"
        )
    if len(coordinators) == 1:
        return next(iter(coordinators.values()))
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=(
            "capture_no_device" if not coordinators else "capture_choose_device"
        ),
    )


def async_register_capture_service(hass: HomeAssistant) -> None:
    """Register the capture action (once per run)."""
    if hass.services.has_service(DOMAIN, SERVICE_CAPTURE):
        return

    async def handle_capture(call: ServiceCall) -> ServiceResponse:
        coord = _pick_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        duration: int = call.data[ATTR_DURATION]
        model_slug = _slug(coord.model) or "unknown"
        label = _slug(call.data[ATTR_LABEL])[:40].strip("_") or "capture"
        version = str((await async_get_integration(hass, DOMAIN)).version)

        _LOGGER.info(
            "Capturing %s (%s) for %d s", coord.address, coord.model, duration
        )
        try:
            recorder = await coord.async_capture(
                duration, f"{model_slug}_{label}", integration_version=version
            )
        except CaptureBusy as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="capture_busy"
            ) from err

        response: dict[str, Any] = {
            "model": coord.model,
            "duration": duration,
            "requests": recorder.writes,
            "answers": recorder.notifications,
            "truncated": recorder.truncated,
            "stopped_early": recorder.stopped_early,
        }
        if recorder.notifications == 0:
            # Device out of range or not connected the whole time: no file
            _LOGGER.info("Capture of %s got no answers, no file written", coord.address)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="capture_no_data"
            )

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = hass.config.path(f"isdt_capture_{model_slug}_{label}_{stamp}.jsonl")
        content = recorder.to_jsonl()

        def _write() -> None:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)

        try:
            await hass.async_add_executor_job(_write)
        except OSError as err:
            _LOGGER.warning("Could not write capture to %s: %s", path, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="capture_write_error",
                translation_placeholders={"path": path, "error": str(err)},
            ) from err

        _LOGGER.info(
            "Capture of %s written to %s (%d requests, %d answers)",
            coord.address,
            path,
            recorder.writes,
            recorder.notifications,
        )
        response["status"] = "ok"
        response["file"] = path
        return response

    hass.services.async_register(
        DOMAIN,
        SERVICE_CAPTURE,
        handle_capture,
        schema=CAPTURE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
