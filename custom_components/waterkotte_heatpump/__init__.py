import asyncio
import logging
import aiohttp
import os
from datetime import timedelta
from pathlib import Path
from typing import List, Collection, Sequence, Any, Tuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ID, CONF_HOST, CONF_USERNAME, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, Event, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as entity_reg, device_registry as device_reg
from homeassistant.helpers.device_registry import DeviceEntry, async_entries_for_config_entry
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
try:
    from homeassistant.helpers.typing import Undefined as HA_UNDEFINED  # type: ignore[attr-defined]
except ImportError:
    from homeassistant.helpers.typing import UNDEFINED as HA_UNDEFINED

from custom_components.waterkotte_heatpump.pywaterkotte_ha import WaterkotteClient
from custom_components.waterkotte_heatpump.pywaterkotte_ha.const import ECOTOUCH, EASYCON
from custom_components.waterkotte_heatpump.pywaterkotte_ha.error import TooManyUsersException, InvalidPasswordException
from custom_components.waterkotte_heatpump.pywaterkotte_ha.tags import WKHPTag
from . import service as waterkotte_service
from .const import (
    CONF_IP,
    CONF_POLLING_INTERVAL,
    CONF_TAGS_PER_REQUEST,
    CONF_BIOS,
    CONF_FW,
    CONF_SERIAL,
    CONF_SERIES,
    CONF_SYSTEMTYPE,
    CONF_ADD_SCHEDULE_ENTITIES,
    CONF_ADD_SERIAL_AS_ID,
    CONF_USE_VENT,
    CONF_USE_HEATING_CURVE,
    CONF_USE_DISINFECTION,
    NAME,
    DOMAIN,
    UUID_PREFIX,
    PLATFORMS,
    STARTUP_MESSAGE,
    SERVICE_SET_HOLIDAY,
    SERVICE_SET_SCHEDULE_DATA,
    SERVICE_SET_DISINFECTION_START_TIME,
    SERVICE_GET_ENERGY_BALANCE,
    SERVICE_GET_ENERGY_BALANCE_MONTHLY,
    FEATURE_VENT,
    FEATURE_HEATING_CURVE,
    FEATURE_DISINFECTION,
    FEATURE_CODE_GEN,
    CONFIG_VERSION,
    CONFIG_MINOR_VERSION
)
from .entity import CustomFriendlyNameEntity

_LOGGER: logging.Logger = logging.getLogger(__package__)


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    if config_entry.version == 1:
        if config_entry.minor_version < 2:
            # update from 1.x to 1.2 [ensure that all unique_id's are lower case!]
            _LOGGER.info(f"async_migrate_entry(): Migration: from v{config_entry.version}.{config_entry.minor_version} to v{CONFIG_VERSION}.{CONFIG_MINOR_VERSION}")
            registry = entity_reg.async_get(hass)

            # 1'st run - ensure that all 'unique_id' are lower case...
            entities = entity_reg.async_entries_for_config_entry(registry, config_entry.entry_id)
            for a_entity in entities:
                if a_entity.unique_id != a_entity.unique_id.lower():
                    new_unique_id = a_entity.unique_id.lower()
                    _LOGGER.info(f"Entity ID: {a_entity.entity_id}, Unique ID: {a_entity.unique_id} updated!")
                    for already_existing_entity in entities:
                        if already_existing_entity.unique_id == new_unique_id:
                            _LOGGER.info(f"Entity ID: {a_entity.entity_id}, Unique ID: {new_unique_id} already exists! - Will PURGE previous {already_existing_entity.entity_id}")
                            registry.async_remove(already_existing_entity.entity_id)

                    registry.async_update_entity(a_entity.entity_id, new_unique_id=new_unique_id)

            # 2'nd run - add the DOMAIN...
            entities = entity_reg.async_entries_for_config_entry(registry, config_entry.entry_id)
            prefix = f"{DOMAIN.lower()}.".lower()
            for a_entity in entities:
                if not a_entity.unique_id.startswith(prefix):
                    new_unique_id = f"{DOMAIN}.{a_entity.unique_id}".lower()
                    _LOGGER.debug(f"Entity ID: {a_entity.entity_id}, Unique ID: {a_entity.unique_id} will be updated!")
                    registry.async_update_entity(a_entity.entity_id, new_unique_id=new_unique_id)

            hass.config_entries.async_update_entry(config_entry, version=CONFIG_VERSION, minor_version=CONFIG_MINOR_VERSION)
            _LOGGER.info(f"async_migrate_entry(): Migration to configuration version {config_entry.version}.{config_entry.minor_version} successful")

        elif config_entry.minor_version < 3:
            _LOGGER.info(f"async_migrate_entry(): Migration: from v{config_entry.version}.{config_entry.minor_version} to v{CONFIG_VERSION}.{CONFIG_MINOR_VERSION}")
            # we need to replace all uuid'
            registry = entity_reg.async_get(hass)
            entities = entity_reg.async_entries_for_config_entry(registry, config_entry.entry_id)

            # the old UUID's start all with the 'DOMAIN.'
            prefix = f"{DOMAIN}.".lower()
            prefix_len = len(prefix)

            # and the old UUID's might end with the serial number (if the user has enabled
            # the option 'CONF_ADD_SERIAL_AS_ID' in the config flow)
            if config_entry.data.get(CONF_ADD_SERIAL_AS_ID, False):
                optional_suffix = config_entry.data.get(CONF_SERIAL, None)
                optional_suffix_len = 0
                if optional_suffix is not None and len(optional_suffix) > 0:
                    optional_suffix = f"_{optional_suffix}"
                    optional_suffix_len = len(optional_suffix)
            else:
                optional_suffix = None
                optional_suffix_len = 0


            new_serial_addon = config_entry.data.get(CONF_SERIAL)
            if new_serial_addon is None or len(new_serial_addon) == 0:
                new_serial_addon = "XXXXXXXX"

            # all is prepared now - so we update all entitis....
            for a_entity in entities:
                a_org_unique_id = a_entity.unique_id
                a_org_entity_id = a_entity.entity_id
                a_type = a_org_entity_id.split(".")[0]

                if a_org_unique_id.startswith(prefix):
                    a_org_unique_id = a_org_unique_id[prefix_len:]

                if optional_suffix is not None and a_org_unique_id.endswith(optional_suffix):
                    a_org_unique_id = a_org_unique_id[: -optional_suffix_len]

                new_unique_id = f"{UUID_PREFIX}{a_type}.{new_serial_addon}_{a_org_unique_id}".lower()
                _LOGGER.info(f"Entity ID: {a_entity.entity_id}, NEW Unique ID: {new_unique_id} updated!")
                registry.async_update_entity(a_entity.entity_id, new_unique_id=new_unique_id)


            # we need tu purge the ALL devices!
            a_device_reg = device_reg.async_get(hass)
            if a_device_reg is not None:
                devices_to_delete = []
                all_domain_devices = []
                for a_config_entry in hass.config_entries.async_entries(DOMAIN):
                    all_domain_devices.extend(async_entries_for_config_entry(a_device_reg, a_config_entry.entry_id))

                for a_device_entry in all_domain_devices:
                    devices_to_delete.append(a_device_entry.id)

                if len(devices_to_delete) > 0:
                    devices_to_delete = list(dict.fromkeys(devices_to_delete))
                    _LOGGER.info(f"async_migrate_entry(): CLEAN ALL {DOMAIN} DeviceEntries: {devices_to_delete}")
                    for a_device_entry_id in devices_to_delete:
                        a_device_reg.async_remove_device(device_id=a_device_entry_id)

            hass.config_entries.async_update_entry(config_entry, version=CONFIG_VERSION, minor_version=CONFIG_MINOR_VERSION)
            _LOGGER.info(f"async_migrate_entry(): Migration to configuration version {config_entry.version}.{config_entry.minor_version} successful")

    return True


async def async_setup(hass: HomeAssistant, config: dict):  # pylint: disable=unused-argument
    """Set up this integration using YAML is not supported."""
    return True


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    if DOMAIN not in hass.data:
        value = "UNKOWN"
        _LOGGER.info(STARTUP_MESSAGE)
        hass.data.setdefault(DOMAIN, {"manifest_version": value})

    # loading a possible existing cookie file (from the .storage so we don't have the need
    # to login to the waterkotte backend with every startup
    cookie_path = str(Path(hass.config.config_dir).joinpath(STORAGE_DIR, f"cookies_waterkotte_heatpump_{config_entry.entry_id}.txt"))

    # ensure that our storage directory exists...
    def prepare_dir():
        os.makedirs(os.path.dirname(cookie_path), exist_ok=True)
    await hass.async_add_executor_job(prepare_dir)

    the_persistent_cookie_jar = aiohttp.CookieJar(unsafe=True)
    if os.path.exists(cookie_path):
        if config_entry.data.get(CONF_PASSWORD) or config_entry.options.get(CONF_PASSWORD):
            try:
                await hass.async_add_executor_job(the_persistent_cookie_jar.load, cookie_path)
                _LOGGER.debug(f"async_setup_entry(): Loaded cookies from file: '{cookie_path}'")
            except Exception as err:
                _LOGGER.info(f"async_setup_entry(): Could not load cookies from {cookie_path}: {type(err).__name__} - {err}")
        else:
            # when there is no password BUT the cookie file still exist... we should delete it!
            def delete_cookie_file():
                os.remove(cookie_path)
            await hass.async_add_executor_job(delete_cookie_file)

    http_session = async_create_clientsession(hass, verify_ssl=False, cookie_jar=the_persistent_cookie_jar)
    coordinator = WKHPDataUpdateCoordinator(hass, config_entry, http_session, cookie_path)
    await coordinator.async_refresh()
    if not coordinator.last_update_success:
        raise ConfigEntryNotReady

    # we check if the operation hours will be returned as TOTAL's (and if this is
    # not the case, we enable it!
    try:
        res = await coordinator.bridge.async_read_value(WKHPTag.OPERATING_HOURS_V2_SHOW_TOTALS_SWITCH_D634)
        if res.get('status', None) == "S_OK":
            if not res.get('value', True):
                _LOGGER.info(f"async_setup_entry(): enable 'total OPERATING_HOURS' counters via OPERATING_HOURS_V2_SHOW_TOTALS_SWITCH_D634")
                await coordinator.bridge.async_write_value(WKHPTag.OPERATING_HOURS_V2_SHOW_TOTALS_SWITCH_D634, True)
    except BaseException as exc:
        _LOGGER.warning(f"async_setup_entry(): could not enable OPERATING_HOURS_V2_SHOW_TOTALS_SWITCH_D634: {type(exc).__name__} - {exc}")

    # ok now init the platforms...
    hass.data[DOMAIN][config_entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    service = waterkotte_service.WaterkotteHeatpumpService(hass, config_entry, coordinator)
    hass.services.async_register(DOMAIN, SERVICE_SET_HOLIDAY, service.set_holiday,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_SET_SCHEDULE_DATA, service.set_schedule_data,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_SET_DISINFECTION_START_TIME, service.set_disinfection_start_time,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_GET_ENERGY_BALANCE, service.get_energy_balance,
                                 supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, SERVICE_GET_ENERGY_BALANCE_MONTHLY, service.get_energy_balance_monthly,
                                 supports_response=SupportsResponse.ONLY)

    # we should check (in any CASE!) if the active tags might have...
    asyncio.create_task(coordinator.update_client_tag_list(hass, config_entry.data.get(CONF_ADD_SERIAL_AS_ID,False), config_entry.entry_id))

    # ok we are done...
    config_entry.async_on_unload(config_entry.add_update_listener(entry_update_listener))
    _LOGGER.info(f"async_setup_entry(): integration setup complete for {config_entry.entry_id}")
    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    _LOGGER.debug(f"async_unload_entry() called for entry: {config_entry.entry_id}")
    unload_ok = await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)

    if unload_ok:
        if DOMAIN in hass.data and config_entry.entry_id in hass.data[DOMAIN]:
            # even if waterkotte does not support logout... I code it here...
            coordinator = hass.data[DOMAIN][config_entry.entry_id]
            await coordinator.bridge._internal_client.logout()

            hass.data[DOMAIN].pop(config_entry.entry_id)

        hass.services.async_remove(DOMAIN, SERVICE_SET_HOLIDAY)
        hass.services.async_remove(DOMAIN, SERVICE_SET_DISINFECTION_START_TIME)
        hass.services.async_remove(DOMAIN, SERVICE_GET_ENERGY_BALANCE)
        hass.services.async_remove(DOMAIN, SERVICE_GET_ENERGY_BALANCE_MONTHLY)

    return unload_ok


async def async_remove_config_entry_device(hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry) -> bool:
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    # Only handle devices belonging to this integration/config entry
    if hasattr(device_entry, "config_entry_id") and config_entry.entry_id != device_entry.config_entry_id:
        return False

    if not any(identifier[0] == DOMAIN for identifier in device_entry.identifiers):
        return False

    # Allow removing dynamic child devices like vehicles/loadpoints.
    return coordinator is not None


async def entry_update_listener(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    _LOGGER.debug(f"entry_update_listener() called for entry: {config_entry.entry_id}")
    await hass.config_entries.async_reload(config_entry.entry_id)


@staticmethod
def generate_tag_list(hass: HomeAssistant, serial_prefix_lc:str, config_entry_id: str) -> List[WKHPTag]:
    _LOGGER.info(f"(re)build tag list...")
    tags = []
    if hass is not None:
        a_entity_reg = entity_reg.async_get(hass)
        if a_entity_reg is not None:
            # we query from the HA entity registry all entities that are created by this
            # 'config_entry' -> we use here just default api calls [no more hacks!]
            for a_entity in entity_reg.async_entries_for_config_entry(registry=a_entity_reg, config_entry_id=config_entry_id):
                if a_entity.disabled is False:
                    # a_entity.unique_id is for sure lower case...
                    a_temp_tag = (a_entity.unique_id)
                    # we just need the last part of the unique_id (after the last dot)
                    a_temp_tag = a_temp_tag.split(".")[1]

                    # we must remove the serial_prefix prefix!!!
                    if a_temp_tag.startswith(serial_prefix_lc):
                        a_temp_tag = a_temp_tag[len(serial_prefix_lc):]

                    #_LOGGER.debug(f"found active a_entity: {a_entity.entity_id} using Tag: {a_temp_tag.upper()}")
                    if a_temp_tag is not None and a_temp_tag.upper() in WKHPTag.__members__:
                        if WKHPTag[a_temp_tag.upper()]:
                            tags.append(WKHPTag[a_temp_tag.upper()])
                    else:
                        _LOGGER.warning(f"Tag: {a_temp_tag} not found in WKHPTag.__members__ !")
    return tags


class WKHPDataUpdateCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, config_entry, http_session, cookie_path:None):

        # we need this to be able to store our session cookie...
        # just for internal usage...
        self._http_session = http_session
        self._cookie_path_on_fs = cookie_path
        self._config_entry = config_entry

        self.name = config_entry.title
        self.device_id = config_entry.data.get(CONF_SERIAL, "XXXXXXXX")

        self.serial_id_addon = None
        if config_entry.data.get(CONF_ADD_SERIAL_AS_ID, False):
            self.serial_id_addon = self.device_id

        self.available_features = []
        if CONF_USE_VENT in config_entry.data and config_entry.data[CONF_USE_VENT]:
            self.available_features.append(FEATURE_VENT)
        if CONF_USE_HEATING_CURVE in config_entry.data and config_entry.data[CONF_USE_HEATING_CURVE]:
            self.available_features.append(FEATURE_HEATING_CURVE)
        if CONF_USE_DISINFECTION in config_entry.data and config_entry.data[CONF_USE_DISINFECTION]:
            self.available_features.append(FEATURE_DISINFECTION)
        _LOGGER.debug(f"available_features: {self.available_features}")

        # prepare the list of tags that we will query from the waterkotte backend... this is based on the entities that are enabled in HA
        _tags = generate_tag_list(hass=hass, serial_prefix_lc=f"{self.device_id}_".lower(), config_entry_id=config_entry.entry_id)

        _system_type = config_entry.data.get(CONF_SYSTEMTYPE, ECOTOUCH)
        # ONLY this values exist in config_entry.options !!! it's much smarter to implement RECONFIGURE!!!
        # CONF_USERNAME
        # CONF_PASSWORD
        # CONF_POLLING_INTERVAL
        # CONF_TAGS_PER_REQUEST
        # CONF_ADD_SCHEDULE_ENTITIES
        self.add_schedule_entities = config_entry.options.get(CONF_ADD_SCHEDULE_ENTITIES, config_entry.data.get(CONF_ADD_SCHEDULE_ENTITIES, False))
        _host = config_entry.options.get(CONF_HOST, config_entry.data.get(CONF_HOST))
        _user = config_entry.options.get(CONF_USERNAME, config_entry.data.get(CONF_USERNAME, "@@@µµµ@@@" if _system_type == EASYCON else "waterkotte"))
        _pwd = config_entry.options.get(CONF_PASSWORD, config_entry.data.get(CONF_PASSWORD, "@@@µµµ@@@" if _system_type == EASYCON else "waterkotte"))
        _tags_num = config_entry.options.get(CONF_TAGS_PER_REQUEST, config_entry.data.get(CONF_TAGS_PER_REQUEST, 10))

        if _system_type == EASYCON:
            # by default, EASYCON does not have a password option... BUT if the user specified login credentials,
            # then we must use them!
            if _user == "@@@µµµ@@@" or _pwd == "@@@µµµ@@@":
                _user = None
                _pwd = None

        self.bridge = WaterkotteClient(host=_host, username=_user, pwd=_pwd, system_type=_system_type,
                                       web_session=http_session, tags=_tags,
                                       tags_per_request=_tags_num, lang=hass.config.language.lower(),
                                       coordinator=self)

        fw = config_entry.data.get(CONF_FW, "unknown-fw")
        bios = config_entry.data.get(CONF_BIOS, "unknown-bios")
        model = config_entry.data.get(CONF_SERIES, "unknown-series")
        if model is None or len(model) == 0 or model.lower() == "none":
            model = "Unknown Series"
        hw_version = config_entry.data.get(CONF_ID, "unknown-hw")
        if hw_version is None or len(hw_version) == 0 or hw_version.lower() == "none":
            hw_version = "Unknown Version"
        # if somebody has a config_entry where the reading of the model or hw_version failed (cause AI and I are stupid!)
        if model == "Unknown Series" or hw_version == "Unknown Version":
            _LOGGER.info(f"async_setup_entry(): Model or HW version is unknown! Model: {model}, HW Version: {hw_version}")
            async def refresh_series_or_hw_version():
                try:
                    await asyncio.sleep(20)  # wait a bit to ensure that the waterkotte backend is ready for us...
                    init_tags = [WKHPTag.INFO_ID, WKHPTag.INFO_SERIES]
                    ret = await self.bridge.async_read_values(init_tags)
                    if ret is not None and len(ret) > 0:
                        a_id = str(ret[WKHPTag.INFO_ID]["value"]).strip()
                        a_series = str(ret[WKHPTag.INFO_SERIES]["value"]).strip()
                        _LOGGER.info(f"refresh_series_or_hw_version(): read {a_id} - {a_series}")
                        new_data = {**self._config_entry.data, CONF_ID: a_id, CONF_SERIES: a_series}
                        self.hass.config_entries.async_update_entry(self._config_entry, data=new_data)

                except Exception as err:
                    _LOGGER.error(f"refresh_series_or_hw_version(): Failed to refresh Model or HW version: {type(err).__name__} - {err}", stack_info=True)
                except asyncio.CancelledError:
                    _LOGGER.debug(f"refresh_series_or_hw_version() cancelled")
            config_entry.async_create_background_task(hass, refresh_series_or_hw_version(), "UpdateConfigEntryCauseOfMissingModelOrHWVersion")

        self._device_info_dict = {
            "identifiers": {(DOMAIN, self.device_id)},
            "manufacturer": NAME,
            "name": NAME,
            "model": model,
            "sw_version": f"{fw} BIOS: {bios}",
            "hw_version": hw_version
        }

        scan_interval = timedelta(seconds=config_entry.options.get(CONF_POLLING_INTERVAL, config_entry.data.get(CONF_POLLING_INTERVAL, 60)))
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=scan_interval)

    async def save_cookies(self):
        """Save cookies to file."""
        if self._cookie_path_on_fs is None:
            _LOGGER.info(f"save_cookies(): Failed to save cookies to fs - no 'self._cookie_path_on_fs' is set")
            return
        try:
            await self.hass.async_add_executor_job(self._http_session.cookie_jar.save, self._cookie_path_on_fs)
            _LOGGER.debug(f"save_cookies(): Saved cookies to file: '{self._cookie_path_on_fs}'")
        except Exception as err:
            _LOGGER.info(f"save_cookies(): Failed to save cookies to {self.cookie_path}: {type(err).__name__} - {err}")

    async def update_client_tag_list(self, hass: HomeAssistant, trim_unique_id: bool, a_config_entry_id: str):
        _LOGGER.debug(f"update_client_tag_list(): rechecking active tags... in 15sec")
        await asyncio.sleep(15)

        _LOGGER.debug(f"update_client_tag_list(): rechecking active tags NOW!")
        self.bridge.tags = generate_tag_list(hass, serial_prefix_lc=f"{self.device_id}_".lower(), config_entry_id=a_config_entry_id)

        _LOGGER.debug(f"update_client_tag_list(): active tags checked... now refresh sensor data")
        await self.async_refresh()

    # Callable[[Event], Any]
    def __call__(self, evt: Event) -> bool:
        _LOGGER.debug(f"__call__(): Event arrived: {evt}")
        return True

    async def _async_update_data(self):
        """Update data via library."""
        try:
            await self.bridge.login()
            _LOGGER.debug(f"_async_update_data(): number of entities to query: {len(self.bridge.tags)} (1 entity can consist of n-tags)")
            result = await self.bridge.async_get_data()
            _LOGGER.debug(f"_async_update_data(): number of entity values read: {len(result)}")

            if self.data is None:
                self.data = {}

            for a_tag_in_result in result:
                if result[a_tag_in_result]["status"] == "S_OK":
                    self.data[a_tag_in_result] = result[a_tag_in_result]

            return self.data

        except UpdateFailed as exception:
            raise UpdateFailed() from exception
        except InvalidPasswordException as invalid_pwd:
            _LOGGER.info(f"_async_update_data(): invalid password for waterkotte! {invalid_pwd}")
            raise UpdateFailed() from invalid_pwd
        except TooManyUsersException as too_many_users:
            _LOGGER.info(f"_async_update_data(): TooManyUsers response from waterkotte - waiting 30sec and then retry...")
            await asyncio.sleep(30)
            raise UpdateFailed() from too_many_users
        except Exception as other:
            _LOGGER.error(f"_async_update_data(): unexpected: {other}", stack_info=True)
            raise UpdateFailed() from other

    async def async_read_values(self, tags: Sequence[WKHPTag]) -> dict:
        """Get data from the API."""
        ret = await self.bridge.async_read_values(tags)
        return ret

    async def async_write_tags(self, kv_pairs: Collection[Tuple[WKHPTag, Any]]) -> dict:
        """Get data from the API."""
        ret = await self.bridge.async_write_values(kv_pairs)
        return ret

    async def async_write_tag(self, tag: WKHPTag, value, entity: Entity = None):
        """Update single data"""
        result = await self.bridge.async_write_value(tag, value)
        _LOGGER.debug(f"write result: {result}")

        if tag in result:
            self.data[tag] = result[tag]
        else:
            _LOGGER.error(f"could not write value: '{value}' to: {tag} result was: {result}")

        # after we have written something to the Waterkotte we should force an update of the data...
        if entity is not None:
            entity.async_schedule_update_ha_state(force_refresh=True)


class WKHPBaseEntity(CustomFriendlyNameEntity):
    _attr_has_entity_name = True

    def __init__(self, entity_type: Platform, coordinator: WKHPDataUpdateCoordinator, description: EntityDescription) -> None:
        super().__init__(coordinator)
        if description.feature is not None and FEATURE_CODE_GEN == description.feature:
            self.code_generated = True
        else:
            self.code_generated = False
        self._attr_translation_key = description.key.lower()
        self.coordinator = coordinator
        self.entity_description = description

        # check, if the feature should be enabled by default (if activated during setup)
        if not description.entity_registry_enabled_default and description.feature is not None:
            if description.feature in self.coordinator.available_features:
                self._attr_entity_registry_enabled_default = True

        if self.coordinator.serial_id_addon is None:
            self.entity_id = f"{entity_type.value}.wkh_{self._attr_translation_key}".lower()
        else:
            self.entity_id = f"{entity_type.value}.wkh_{self.coordinator.serial_id_addon}_{self._attr_translation_key}".lower()

        # our new UUID prefix is now: "wakohepu_uid_{entity_type}.{serial}_{tag}".lower()
        self._uuid_prefix = f"{UUID_PREFIX}{entity_type.value}.{self.coordinator.device_id}_".lower()

    @property
    def unique_id(self):
        """Return a unique ID to use for this entity."""
        return f"{self._uuid_prefix}{self._attr_translation_key}"

    def _name_internal(self, device_class_name: str | None, platform_translations: dict[str, Any], ) -> str | None:
        if self.code_generated and self._attr_translation_key:
            return self._name_internal_code_generated(self._attr_translation_key, platform_translations)
        else:
            return super()._name_internal(device_class_name, platform_translations)

    def _name_internal_code_generated(self, key: str, platform_translations: dict[str, Any]):
        temp = key.lower().replace('_', ' ')
        temp = temp.replace(' enable', '')
        temp = temp.replace(' value', '')
        a_list = ["schedule", "heating", "cooling", "water", "pool", "solar", "pv",
                  "mix1", "mix2", "mix3", "buffer tank circulation pump", "adjust",
                  "1mo", "2tu", "3we", "4th", "5fr", "6sa", "7su",
                  "start time", "end time"]
        for a_key in a_list:
            f_key = f"component.{self.platform.platform_name}.entity.code_gen.{a_key.replace(' ', '_')}.name"
            if f_key in platform_translations:
                temp = temp.replace(a_key, platform_translations.get(f_key))
            else:
                _LOGGER.warning(f"{a_key} -> {f_key} not found in platform_translations")

        return temp  # .title()

    @property
    def wkhp_tag(self):
        """Return a unique ID to use for this entity."""
        return self.entity_description.tag

    @property
    def device_info(self) -> dict:
        return self.coordinator._device_info_dict

    @property
    def available(self):
        """Return True if entity is available."""
        return self.coordinator.last_update_success

    def _friendly_name_internal(self) -> str | None:
        """Return the friendly name.

        If has_entity_name is False, this returns self.name
        If has_entity_name is True, this returns device.name + self.name
        """
        name = self.name
        if name is HA_UNDEFINED:
            name = None

        if not self.has_entity_name or not (device_entry := self.device_entry):
            return name

        device_name = device_entry.name_by_user or device_entry.name
        if name is None and self.use_device_name:
            return f"[WKHP] {device_name}"

        # check if there is a user specified entity name (overwritten)
        if registry_entry := self.registry_entry:
            if registry_entry.has_entity_name and registry_entry.name is not None:
                name = registry_entry.name

        return f"[WKHP] {name}"