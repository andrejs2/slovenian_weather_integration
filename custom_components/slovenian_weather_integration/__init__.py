"""The Slovenian Weather Integration."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers import config_validation as cv

from .api_tracker import async_get_tracked_session
from .const import (
    DOMAIN,
    MODULE_AGROMETEO,
    MODULE_AIR_QUALITY,
    MODULE_AVALANCHE,
    MODULE_BIO_WEATHER,
    MODULE_UTCI,
    MODULE_MOUNTAIN,
    MODULE_PLATFORMS,
    MODULE_RADAR,
    MODULE_SKI,
    MODULE_TEXT_FORECAST,
    MODULE_WARNINGS,
    MODULE_WEATHER,
    MODULE_WEBCAMS,
    ArsoConfigEntry,
    ArsoRuntimeData,
    get_enabled_modules,
)
from .coordinator import (
    AgrometeoCoordinator,
    AirQualityCoordinator,
    ArsoDataUpdateCoordinator,
    AvalancheCoordinator,
    UtciCoordinator,
    BioWeatherCoordinator,
    MountainForecastCoordinator,
    SkiResortCoordinator,
    TextForecastCoordinator,
    WarningsCoordinator,
    WebcamCoordinator,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_REFRESH = "refresh"
ATTR_MODULES = "modules"

# Module -> ArsoRuntimeData attribute holding its coordinator
_MODULE_COORDINATORS: dict[str, str] = {
    MODULE_WEATHER: "coordinator",
    MODULE_WEBCAMS: "webcam_coordinator",
    MODULE_WARNINGS: "warnings_coordinator",
    MODULE_TEXT_FORECAST: "text_forecast_coordinator",
    MODULE_BIO_WEATHER: "bio_weather_coordinator",
    MODULE_MOUNTAIN: "mountain_coordinator",
    MODULE_SKI: "ski_coordinator",
    MODULE_AGROMETEO: "agrometeo_coordinator",
    MODULE_AIR_QUALITY: "air_quality_coordinator",
    MODULE_UTCI: "utci_coordinator",
    MODULE_AVALANCHE: "avalanche_coordinator",
}

REFRESH_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_MODULES): vol.All(
            cv.ensure_list, [vol.In(list(_MODULE_COORDINATORS))]
        )
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the refresh service."""

    async def _async_handle_refresh(call: ServiceCall) -> None:
        """Refresh the given modules (default: all) of every loaded entry.

        Each coordinator still enforces the 30-minute minimum between ARSO
        requests, so calling this more often only logs a skip.
        """
        modules = call.data.get(ATTR_MODULES) or list(_MODULE_COORDINATORS)
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state is not ConfigEntryState.LOADED:
                continue
            for module in modules:
                coord = getattr(entry.runtime_data, _MODULE_COORDINATORS[module], None)
                if coord is not None:
                    await coord.async_request_refresh()

    hass.services.async_register(
        DOMAIN, SERVICE_REFRESH, _async_handle_refresh, schema=REFRESH_SCHEMA
    )
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: ArsoConfigEntry
) -> bool:
    """Set up Slovenian Weather Integration from a config entry."""
    modules = get_enabled_modules(entry)
    _LOGGER.debug(
        "Setting up ARSO entry %s (%s). Enabled modules: %s. Options: %s",
        entry.entry_id,
        entry.data.get("location"),
        {k: v for k, v in modules.items() if v},
        dict(entry.options),
    )

    # Integration-wide tracked session: counts requests per domain and applies
    # back-off across all config entries, the config flow and image entities
    session = async_get_tracked_session(hass)
    tracker = session.tracker

    # Weather coordinator is always created
    coordinator = ArsoDataUpdateCoordinator(hass, entry, session=session)
    await coordinator.async_config_entry_first_refresh()

    # Optional coordinators based on enabled modules
    text_forecast_coord = None
    if modules.get(MODULE_TEXT_FORECAST):
        text_forecast_coord = TextForecastCoordinator(hass, entry, session=session)
        await text_forecast_coord.async_config_entry_first_refresh()

    bio_weather_coord = None
    if modules.get(MODULE_BIO_WEATHER):
        bio_weather_coord = BioWeatherCoordinator(hass, entry, session=session)
        await bio_weather_coord.async_config_entry_first_refresh()

    mountain_coord = None
    if modules.get(MODULE_MOUNTAIN):
        mountain_coord = MountainForecastCoordinator(hass, entry, session=session)
        await mountain_coord.async_config_entry_first_refresh()

    ski_coord = None
    if modules.get(MODULE_SKI):
        ski_coord = SkiResortCoordinator(hass, entry, session=session)
        await ski_coord.async_config_entry_first_refresh()

    agrometeo_coord = None
    if modules.get(MODULE_AGROMETEO):
        agrometeo_coord = AgrometeoCoordinator(hass, entry, session=session)
        await agrometeo_coord.async_config_entry_first_refresh()

    air_quality_coord = None
    _LOGGER.debug(
        "AQ check: module_enabled=%s, aq_stations=%s",
        modules.get(MODULE_AIR_QUALITY),
        entry.options.get("aq_stations", []),
    )
    if modules.get(MODULE_AIR_QUALITY):
        air_quality_coord = AirQualityCoordinator(hass, entry, session=session)
        await air_quality_coord.async_config_entry_first_refresh()
        _LOGGER.debug(
            "AQ coordinator created. data keys: %s",
            list((air_quality_coord.data or {}).keys()),
        )

    utci_coord = None
    if modules.get(MODULE_UTCI):
        utci_coord = UtciCoordinator(hass, entry, session=session)
        await utci_coord.async_config_entry_first_refresh()

    avalanche_coord = None
    if modules.get(MODULE_AVALANCHE):
        avalanche_coord = AvalancheCoordinator(hass, entry, session=session)
        await avalanche_coord.async_config_entry_first_refresh()

    warnings_coord = None
    if modules.get(MODULE_WARNINGS):
        warnings_coord = WarningsCoordinator(hass, entry, coordinator, session=session)
        await warnings_coord.async_config_entry_first_refresh()

    webcam_coord = None
    if modules.get(MODULE_WEBCAMS):
        webcam_coord = WebcamCoordinator(hass, entry, session=session)
        await webcam_coord.async_config_entry_first_refresh()

    # Determine which platforms to load
    platforms: set[Platform] = set()
    for mod_name, enabled in modules.items():
        if enabled and mod_name in MODULE_PLATFORMS:
            platforms.update(MODULE_PLATFORMS[mod_name])

    platform_list = list(platforms)

    entry.runtime_data = ArsoRuntimeData(
        coordinator=coordinator,
        text_forecast_coordinator=text_forecast_coord,
        bio_weather_coordinator=bio_weather_coord,
        mountain_coordinator=mountain_coord,
        ski_coordinator=ski_coord,
        webcam_coordinator=webcam_coord,
        agrometeo_coordinator=agrometeo_coord,
        air_quality_coordinator=air_quality_coord,
        utci_coordinator=utci_coord,
        warnings_coordinator=warnings_coord,
        avalanche_coordinator=avalanche_coord,
        api_tracker=tracker,
        loaded_platforms=platform_list,
    )

    await hass.config_entries.async_forward_entry_setups(entry, platform_list)

    # Reload when options change (e.g. module toggling)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ArsoConfigEntry
) -> bool:
    """Unload ARSO Weather config entry."""
    return await hass.config_entries.async_unload_platforms(
        entry, entry.runtime_data.loaded_platforms
    )


async def _async_options_updated(
    hass: HomeAssistant, entry: ArsoConfigEntry
) -> None:
    """Reload integration when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
