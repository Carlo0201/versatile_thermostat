# pylint: disable=line-too-long, too-many-lines, invalid-name

"""Config flow for Versatile Thermostat integration."""
from __future__ import annotations

from typing import Any
import re
from vtherm_api.log_collector import get_vtherm_logger
import copy
from collections.abc import Mapping  # pylint: disable=import-error
import voluptuous as vol

from homeassistant.core import callback
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow as HAConfigFlow,
    OptionsFlow,
)
from homeassistant.const import UnitOfTemperature

from homeassistant.data_entry_flow import FlowHandler, FlowResult
from homeassistant.exceptions import TemplateError
from homeassistant.helpers.template import Template

from .const import *  # pylint: disable=wildcard-import, unused-wildcard-import
from .config_schema import *  # pylint: disable=wildcard-import, unused-wildcard-import
from .vtherm_central_api import VersatileThermostatAPI
from .commons import check_and_extract_service_configuration
from .humidity import find_humidity_sensor_candidates
from .heating_boiler_collector import OrchestrationConfigError, parse_orchestration_config
from .heating_pdc_collector import KEY_EXTERNAL_OWNERS as PDC_KEY_EXTERNAL_OWNERS, PdcConfigError, parse_pdc_config

COMES_FROM = "comes_from"
PLUGINS_LINK_PLACEHOLDER = "plugins_link"
PLUGINS_LINK = "[plugins](https://www.versatile-thermostat.org/en/plugins/)"

_LOGGER = get_vtherm_logger(__name__)

def add_suggested_values_to_schema(
    data_schema: vol.Schema, suggested_values: Mapping[str, Any]
) -> vol.Schema:
    """Make a copy of the schema, populated with suggested values.

    For each schema marker matching items in `suggested_values`,
    the `suggested_value` will be set. The existing `suggested_value` will
    be left untouched if there is no matching item.
    """
    schema = {}
    for key, val in data_schema.schema.items():
        new_key = key
        if key in suggested_values and isinstance(key, vol.Marker):
            # Copy the marker to not modify the flow schema
            new_key = copy.copy(key)
            new_key.description = {"suggested_value": suggested_values[key]}
        schema[new_key] = val
    _LOGGER.debug("add_suggested_values_to_schema: schema=%s", schema)
    return vol.Schema(schema)


class VersatileThermostatBaseConfigFlow(FlowHandler):
    """The base Config flow class. Used to put some code in commons."""

    VERSION = CONFIG_VERSION
    MINOR_VERSION = CONFIG_MINOR_VERSION

    # The ``control`` mode of the boiler orchestration is offered only by the options
    # flow of an existing central configuration, behind an explicit confirmation step.
    _ho_allow_control = False
    # Same gate for the PDC orchestration: ``control`` is offered only when this is True
    # (the options flow uses ``HO_PDC_CONTROL_ENABLED``).
    _pdc_allow_control = False

    def __init__(self, infos) -> None:
        super().__init__()
        _LOGGER.debug("CTOR BaseConfigFlow infos: %s", infos)
        self._infos: dict = infos
        self._learning_type_changed = False
        self._placeholders = {
            CONF_NAME: "",
            PLUGINS_LINK_PLACEHOLDER: PLUGINS_LINK,
        }

        # VTherm API should have been initialized before arriving here
        vtherm_api = VersatileThermostatAPI.get_vtherm_api()
        if vtherm_api is not None:
            self._central_config = vtherm_api.find_central_configuration()
        else:
            self._central_config = None

        self._init_central_config_flags(infos)
        self._init_feature_flags(infos)

    def _init_feature_flags(self, _):
        """Fix features selection depending to infos"""
        is_central_config = (
            self._infos.get(CONF_THERMOSTAT_TYPE) == CONF_THERMOSTAT_CENTRAL_CONFIG
        )

        self._infos[CONF_USE_WINDOW_FEATURE] = (
            self._infos.get(CONF_USE_WINDOW_CENTRAL_CONFIG, False)
            or self._infos.get(CONF_WINDOW_SENSOR) is not None
            or self._infos.get(CONF_WINDOW_AUTO_OPEN_THRESHOLD) is not None
        )
        self._infos[CONF_USE_MOTION_FEATURE] = self._infos.get(
            CONF_USE_MOTION_FEATURE, False
        ) and (self._infos.get(CONF_MOTION_SENSOR) is not None or is_central_config)

        self._infos[CONF_USE_POWER_FEATURE] = (
            self._infos.get(CONF_USE_POWER_CENTRAL_CONFIG, False)
            or self._infos.get(CONF_USE_POWER_FEATURE, False)
            or (is_central_config and self._infos.get(CONF_POWER_SENSOR) is not None and self._infos.get(CONF_MAX_POWER_SENSOR) is not None)
        )
        self._infos[CONF_USE_PRESENCE_FEATURE] = (
            self._infos.get(CONF_USE_PRESENCE_CENTRAL_CONFIG, False)
            or self._infos.get(CONF_PRESENCE_SENSOR) is not None
        )

        self._infos[CONF_USE_CENTRAL_BOILER_FEATURE] = (
            self._infos.get(CONF_CENTRAL_BOILER_ACTIVATION_SRV) is not None
            and self._infos.get(CONF_CENTRAL_BOILER_DEACTIVATION_SRV) is not None
        )

        self._infos[CONF_USE_AUTO_START_STOP_FEATURE] = (
            self._infos.get(CONF_USE_AUTO_START_STOP_FEATURE, False) is True
            and self._infos.get(CONF_THERMOSTAT_TYPE) == CONF_THERMOSTAT_CLIMATE
        )

        self._infos[CONF_USE_HEATING_FAILURE_DETECTION_FEATURE] = self._infos.get(
            CONF_USE_HEATING_FAILURE_DETECTION_FEATURE, False
        )

    def _init_central_config_flags(self, infos):
        """Initialisation of central configuration flags"""
        is_empty: bool = not bool(infos)
        for config in (
            CONF_USE_MAIN_CENTRAL_CONFIG,
            CONF_USE_TPI_CENTRAL_CONFIG,
            CONF_USE_WINDOW_CENTRAL_CONFIG,
            CONF_USE_MOTION_CENTRAL_CONFIG,
            CONF_USE_POWER_CENTRAL_CONFIG,
            CONF_USE_PRESETS_CENTRAL_CONFIG,
            CONF_USE_PRESENCE_CENTRAL_CONFIG,
            CONF_USE_ADVANCED_CENTRAL_CONFIG,
            CONF_USE_LOCK_CENTRAL_CONFIG,
            CONF_USE_CENTRAL_MODE,
        ):
            if not is_empty:
                current_config = self._infos.get(config, None)

                self._infos[config] = self._central_config is not None and (
                    current_config is True or current_config is None
                )
                # self._infos[config] = current_config is True or (
                #     current_config is None and self._central_config is not None
                # )
            else:
                self._infos[config] = self._central_config is not None

        if COMES_FROM in self._infos:
            del self._infos[COMES_FROM]

    def is_valve_regulation_selected(self, infos) -> bool:
        """True of the valve regulation mode is selected"""
        return infos.get(CONF_AUTO_REGULATION_MODE, None) == CONF_AUTO_REGULATION_VALVE

    def is_sync_device_internal_temp_selected(self, infos) -> bool:
        """True if the synchronize device internal temperature mode is selected"""
        return infos.get(CONF_SYNC_DEVICE_INTERNAL_TEMP, False) is True

    def check_valve_regulation_nb_entities(self, data: dict, step_id=None) -> bool:
        """Check the number of entities for Valve regulation"""
        if step_id not in ["type", "valve_regulation", "check_complete"]:
            return True

        underlyings_to_check = data if step_id == "type" else self._infos
        # underlyings_to_check = self._infos  # data if step_id == "type" else self._infos
        regulation_infos_to_check = (
            data if step_id == "valve_regulation" else self._infos
        )

        ret = True
        if (
            self.is_valve_regulation_selected(underlyings_to_check)
            and step_id != "type"
        ):
            nb_unders = len(underlyings_to_check.get(CONF_UNDERLYING_LIST))
            nb_opening = len(
                regulation_infos_to_check.get(CONF_OPENING_DEGREE_LIST, [])
            )
            nb_closing = len(
                regulation_infos_to_check.get(CONF_CLOSING_DEGREE_LIST, [])
            )
            if nb_unders != nb_opening or (nb_unders != nb_closing and nb_closing > 0):
                ret = False
        return ret

    def check_sync_device_internal_temp_nb_entities(self, data: dict, step_id=None) -> bool:
        """Check the number of entities for synchronize device internal temperature"""
        if step_id not in ["type", "sync_device_internal_temp", "check_complete"]:
            return True

        underlyings_to_check = data if step_id == "type" else self._infos
        # underlyings_to_check = self._infos  # data if step_id == "type" else self._infos
        regulation_infos_to_check = data if step_id == "sync_device_internal_temp" else self._infos

        ret = True
        if self.is_sync_device_internal_temp_selected(underlyings_to_check) and step_id != "type":
            nb_unders = len(underlyings_to_check.get(CONF_UNDERLYING_LIST))
            nb_sync = len(regulation_infos_to_check.get(CONF_SYNC_ENTITY_LIST, []))
            if nb_unders != nb_sync:
                ret = False
        return ret

    async def validate_input(self, data: dict, step_id) -> None:
        """Validate the user input allows us to connect.

        Data has the keys from STEP_*_DATA_SCHEMA with values provided by the user.
        """

        # check the entity_ids
        for conf in [
            CONF_UNDERLYING_LIST,
            CONF_TEMP_SENSOR,
            CONF_HUMIDITY_SENSOR,
            CONF_EXTERNAL_TEMP_SENSOR,
            CONF_WINDOW_SENSOR,
            CONF_MOTION_SENSOR,
            CONF_POWER_SENSOR,
            CONF_MAX_POWER_SENSOR,
            CONF_PRESENCE_SENSOR,
            CONF_OFFSET_CALIBRATION_LIST,
            CONF_OPENING_DEGREE_LIST,
            CONF_CLOSING_DEGREE_LIST,
        ]:
            d = data.get(conf, None)  # pylint: disable=invalid-name
            if not isinstance(d, list):
                d = [d]
            for e in d:
                if e is not None and self.hass.states.get(e) is None:
                    _LOGGER.error(
                        "Entity id %s doesn't have any state. We cannot use it in the Versatile Thermostat configuration",  # pylint: disable=line-too-long
                        e,
                    )
                    raise UnknownEntity(conf)

        # Check that only one window feature is used
        ws = self._infos.get(CONF_WINDOW_SENSOR)  # pylint: disable=invalid-name
        waot = data.get(CONF_WINDOW_AUTO_OPEN_THRESHOLD)
        wact = data.get(CONF_WINDOW_AUTO_CLOSE_THRESHOLD)
        wamd = data.get(CONF_WINDOW_AUTO_MAX_DURATION)
        if ws is not None and (
            waot is not None or wact is not None or wamd is not None
        ):
            _LOGGER.error(
                "Only one window detection method should be used. Use window_sensor or auto window open detection but not both"
            )
            raise WindowOpenDetectionMethod(CONF_WINDOW_AUTO_OPEN_THRESHOLD)

        # Check that is USE_CENTRAL config is used, that a central config exists
        if self._central_config is None:
            for conf in [
                CONF_USE_MAIN_CENTRAL_CONFIG,
                CONF_USE_TPI_CENTRAL_CONFIG,
                CONF_USE_WINDOW_CENTRAL_CONFIG,
                CONF_USE_MOTION_CENTRAL_CONFIG,
                CONF_USE_POWER_CENTRAL_CONFIG,
                CONF_USE_PRESENCE_CENTRAL_CONFIG,
                CONF_USE_PRESETS_CENTRAL_CONFIG,
                CONF_USE_ADVANCED_CENTRAL_CONFIG,
                CONF_USE_LOCK_CENTRAL_CONFIG,
                CONF_USE_CENTRAL_MODE,
                # CONF_USE_CENTRAL_BOILER_FEATURE, this is for Central Config
                CONF_USED_BY_CENTRAL_BOILER,
            ]:
                if data.get(conf) is True:
                    _LOGGER.error(
                        "The use of central configuration need a central configuration Versatile Thermostat instance"
                    )
                    raise NoCentralConfig(conf)

        # Check the service for central boiler format
        if self._infos.get(CONF_USE_CENTRAL_BOILER_FEATURE):
            for conf in [
                CONF_CENTRAL_BOILER_ACTIVATION_SRV,
                CONF_CENTRAL_BOILER_DEACTIVATION_SRV,
            ]:
                try:
                    service_config = check_and_extract_service_configuration(data.get(conf))
                    if service_config.get("is_template"):
                        Template(service_config["attribute_value"], self.hass).ensure_valid()
                except (ServiceConfigurationError, TemplateError) as err:
                    raise ServiceConfigurationError(conf) from err

        # Check that the number of offet_calibration and opening_degree and closing_degree are equals
        # to the number of underlying entities
        if not self.check_valve_regulation_nb_entities(data, step_id):
            raise ValveRegulationNbEntitiesIncorrect()

        if not self.check_sync_device_internal_temp_nb_entities(data, step_id):
            raise SyncDeviceInternalTempNbEntitiesIncorrect()

        # Validate the min/max opening degrees control parameters.
        # This is shared between over_valve (step 'type': valves are the underlying
        # entities) and over_climate with valve regulation (step 'valve_regulation':
        # valves are the opening degree entities)
        valve_entities = data.get(CONF_OPENING_DEGREE_LIST) or data.get(
            CONF_UNDERLYING_LIST
        )
        self._validate_valve_control_parameters(data, valve_entities or [])

        # These validations depend on the active configuration-flow step and
        # do not belong to the shared valve parameter validation.
        if (
            self._infos.get(CONF_THERMOSTAT_TYPE) == CONF_THERMOSTAT_SWITCH
            and step_id == "type"
        ):
            if not self.check_vswitch_configuration(data):
                raise VirtualSwitchConfigurationIncorrect(CONF_VSWITCH_ON_CMD_LIST)

        if data.get(CONF_LOCK_CODE) is not None:
            if not re.match(r"^\d{4}$", str(data.get(CONF_LOCK_CODE))):
                raise LockCodeIncorrect()

    def _validate_valve_control_parameters(
        self, data: dict, valve_entities: list
    ) -> None:
        """Validate the valve control parameters (min/max opening degrees, cardinality).

        Shared between over_valve (step 'type') and over_climate valve regulation
        (step 'valve_regulation'). Raises the ValveRegulation* exceptions.
        """
        # Check that the min_opening_degrees is correctly set
        min_opening_degrees_list: list[int] = []
        raw_list = data.get(CONF_MIN_OPENING_DEGREES, None)
        if raw_list:
            try:
                min_opening_degrees_list = [int(x.strip()) for x in raw_list.split(",")]
                if any(x < 0 for x in min_opening_degrees_list):
                    raise ValueError
            except ValueError as exc:
                raise ValveRegulationMinOpeningDegreesIncorrect(
                    CONF_MIN_OPENING_DEGREES
                ) from exc

        # Check that the max_opening_degrees is correctly set
        max_opening_degrees_list: list[int] = []
        raw_list = data.get(CONF_MAX_OPENING_DEGREES, None)
        if raw_list:
            try:
                max_opening_degrees_list = [int(x.strip()) for x in raw_list.split(",")]
                if len(max_opening_degrees_list) > len(valve_entities):
                    raise ValveRegulationCardinalityIncorrect(
                        CONF_MAX_OPENING_DEGREES
                    )
                # max opening degrees should be > 0 and <= the max of the underlying valve
                for valve_idx, valve_max in enumerate(max_opening_degrees_list):
                    valve_state = self.hass.states.get(valve_entities[valve_idx])
                    if (
                        valve_max <= 0
                        or valve_state is None
                        or valve_max > valve_state.attributes.get("max", 100)
                    ):
                        raise ValueError
            except ValveRegulationCardinalityIncorrect:
                raise
            except ValueError as exc:
                raise ValveRegulationMaxOpeningDegreesIncorrect(
                    CONF_MAX_OPENING_DEGREES
                ) from exc

        # Check that the min/max lists don't contain more values than the number of valves
        # (the rule is now also applied to over_climate valve regulation)
        nb_valves = len(valve_entities or [])
        for lst in (min_opening_degrees_list, max_opening_degrees_list):
            if len(lst) > nb_valves:
                raise ValveRegulationCardinalityIncorrect(
                    CONF_MIN_OPENING_DEGREES
                    if lst is min_opening_degrees_list
                    else CONF_MAX_OPENING_DEGREES
                )

        # Check that max_opening_degrees > min_opening_degrees for each valve
        # (default values are 0 and 100 for indexes beyond the lists)
        for idx in range(nb_valves):
            min_val = (
                min_opening_degrees_list[idx]
                if idx < len(min_opening_degrees_list)
                else 0
            )
            max_val = (
                max_opening_degrees_list[idx]
                if idx < len(max_opening_degrees_list)
                else self.hass.states.get(valve_entities[idx]).attributes.get("max", 100)
            )
            if max_val <= min_val:
                raise ValveRegulationMinMaxOpeningDegreesIncorrect(
                    CONF_MAX_OPENING_DEGREES
                )

    def check_vswitch_configuration(self, data) -> bool:
        """Check the Virtual switch configuration and return True if the configuration is correct"""
        nb_under = len(data.get(CONF_UNDERLYING_LIST, []))

        # check format of each command_on
        for command in data.get(CONF_VSWITCH_ON_CMD_LIST, []) + data.get(CONF_VSWITCH_OFF_CMD_LIST, []):
            pattern = r"^(?P<command>[^\s/]+)(?:/(?P<argument>[^\s:]+)(?::(?P<value>[^\s]+))?)?$"
            if not re.match(pattern, command):
                return False

        nb_command_on = len(data.get(CONF_VSWITCH_ON_CMD_LIST, []))
        nb_command_off = len(data.get(CONF_VSWITCH_OFF_CMD_LIST, []))
        if (nb_command_on == nb_under or nb_command_on == 0) and (nb_command_off == nb_under or nb_command_off == 0):
            # There is enough command_on and off
            # Check if one under is not a switch (which have default command).
            if any(
                not thermostat_type.startswith(SWITCH_DOMAIN) and not thermostat_type.startswith(INPUT_BOOLEAN_DOMAIN) for thermostat_type in data.get(CONF_UNDERLYING_LIST, [])
            ):
                if nb_command_on != nb_under or nb_command_off != nb_under:
                    return False
            return True
        return False

    def check_config_complete(self, infos) -> bool:
        """True if the config is now complete (ie all mandatory attributes are set)"""
        is_central_config = (
            infos.get(CONF_THERMOSTAT_TYPE) == CONF_THERMOSTAT_CENTRAL_CONFIG
        )
        if is_central_config:
            if (
                infos.get(CONF_NAME) is None
                or infos.get(CONF_EXTERNAL_TEMP_SENSOR) is None
            ):
                return False

            if infos.get(CONF_USE_POWER_FEATURE, False) is True and (
                infos.get(CONF_POWER_SENSOR, None) is None
                or infos.get(CONF_MAX_POWER_SENSOR, None) is None
            ):
                return False

            if (
                infos.get(CONF_USE_PRESENCE_FEATURE, False) is True
                and infos.get(CONF_PRESENCE_SENSOR, None) is None
            ):
                return False

            if self._infos[CONF_USE_CENTRAL_BOILER_FEATURE] and (
                not self._infos.get(CONF_CENTRAL_BOILER_ACTIVATION_SRV, False)
                or len(self._infos.get(CONF_CENTRAL_BOILER_ACTIVATION_SRV)) <= 0
                or not self._infos.get(CONF_CENTRAL_BOILER_DEACTIVATION_SRV, False)
                or len(self._infos.get(CONF_CENTRAL_BOILER_DEACTIVATION_SRV)) <= 0
            ):
                return False
        else:
            if (
                infos.get(CONF_NAME) is None
                or infos.get(CONF_TEMP_SENSOR) is None
                or infos.get(CONF_CYCLE_MIN) is None
            ):
                return False

            if (
                infos.get(CONF_USE_MAIN_CENTRAL_CONFIG, False) is False
                and infos.get(CONF_EXTERNAL_TEMP_SENSOR) is None
            ):
                return False

            # checks that at least one underlying is set but not it central configuration
            if len(infos.get(CONF_UNDERLYING_LIST, [])) < 1:
                return False

            if (
                infos.get(CONF_USE_MOTION_FEATURE, False) is True
                and infos.get(CONF_MOTION_SENSOR, None) is None
            ):
                return False

            if infos.get(CONF_USE_POWER_FEATURE, False) is True and infos.get(CONF_USE_POWER_CENTRAL_CONFIG, False) is False and infos.get(CONF_PRESET_POWER, None) is None:
                return False

            if (
                infos.get(CONF_USE_PRESENCE_FEATURE, False) is True
                and infos.get(CONF_USE_PRESENCE_CENTRAL_CONFIG, False) is False
                and infos.get(CONF_PRESENCE_SENSOR, None) is None
            ):
                return False

            if infos.get(CONF_USE_ADVANCED_CENTRAL_CONFIG, False) is False and (
                infos.get(CONF_SAFETY_DELAY_MIN, -1) == -1 or infos.get(CONF_SAFETY_MIN_ON_PERCENT, -1) == -1 or infos.get(CONF_SAFETY_DEFAULT_ON_PERCENT, -1) == -1
            ):
                return False

            if (
                infos.get(CONF_PROP_FUNCTION, None) == PROPORTIONAL_FUNCTION_TPI
                and infos.get(CONF_USE_TPI_CENTRAL_CONFIG, False) is False
                and (
                    infos.get(CONF_TPI_COEF_INT, None) is None
                    or infos.get(CONF_TPI_COEF_EXT) is None
                )
            ):
                return False

            if (
                infos.get(CONF_USE_PRESETS_CENTRAL_CONFIG, False) is True
                and self._central_config is None
            ):
                return False

            if not self.check_valve_regulation_nb_entities(infos, "check_complete"):
                return False

            if not self.check_sync_device_internal_temp_nb_entities(infos, "check_complete"):
                return False

        return True

    def merge_user_input(self, data_schema: vol.Schema, user_input: dict):
        """For each schema entry not in user_input, set or remove values in infos"""
        self._infos.update(user_input)
        for key, _ in data_schema.schema.items():
            if key not in user_input and isinstance(key, vol.Marker):
                _LOGGER.debug(
                    "add_empty_values_to_user_input: %s is not in user_input", key
                )
                if key in self._infos:
                    self._infos.pop(key)
            # else:  This don't work but I don't know why. _infos seems broken after this (Not serializable exactly)
            #     self._infos[key] = user_input[key]

        _LOGGER.debug("merge_user_input: infos is now %s", self._infos)

    async def generic_step(self, step_id, data_schema, user_input, next_step_function):
        """A generic method step"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_%s user_input=%s", step_id, user_input
        )

        defaults = self._infos.copy()
        errors = {}

        if user_input is not None:
            defaults.update(user_input or {})
            try:
                await self.validate_input(user_input, step_id)
            except UnknownEntity as err:
                errors[str(err)] = "unknown_entity"
            except WindowOpenDetectionMethod as err:
                errors[str(err)] = "window_open_detection_method"
            except NoCentralConfig as err:
                errors[str(err)] = "no_central_config"
            except ServiceConfigurationError as err:
                errors[str(err)] = "service_configuration_format"
            except ConfigurationNotCompleteError as err:
                errors["base"] = "configuration_not_complete"
            except ValveRegulationNbEntitiesIncorrect as err:
                errors["base"] = "valve_regulation_nb_entities_incorrect"
            except SyncDeviceInternalTempNbEntitiesIncorrect as err:
                errors["base"] = "sync_device_internal_temp_nb_entities_incorrect"
            except ValveRegulationMinOpeningDegreesIncorrect as err:
                errors[str(err)] = "min_opening_degrees_format"
            except ValveRegulationMaxOpeningDegreesIncorrect as err:
                errors[str(err)] = "max_opening_degrees_format"
            except ValveRegulationMinMaxOpeningDegreesIncorrect as err:
                errors[str(err)] = "min_max_opening_degrees_inconsistent"
            except ValveRegulationCardinalityIncorrect as err:
                errors[str(err)] = "valve_control_parameters_cardinality_incorrect"
            except VirtualSwitchConfigurationIncorrect as err:
                errors["base"] = "vswitch_configuration_incorrect"
            except LockCodeIncorrect:
                errors["base"] = "lock_code_incorrect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                self.merge_user_input(data_schema, user_input)
                # Add default values for central config flags
                self._init_central_config_flags(self._infos)
                _LOGGER.debug("_info is now: %s", self._infos)
                return await next_step_function()

        # ds = schema_defaults(data_schema, **defaults)  # pylint: disable=invalid-name
        ds = add_suggested_values_to_schema(
            data_schema=data_schema, suggested_values=defaults
        )  # pylint: disable=invalid-name

        return self.async_show_form(
            step_id=step_id,
            data_schema=ds,
            errors=errors,
            description_placeholders=self._placeholders,
        )

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        """Handle the flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_user user_input=%s", user_input)

        # Always do a fresh lookup (not from __init__ cache) to handle same-session deletions
        vtherm_api = VersatileThermostatAPI.get_vtherm_api()
        central_config = vtherm_api.find_central_configuration() if vtherm_api else None

        # Exclude the central config type if one already exists (it must be unique)
        if central_config is not None:
            available_types = [t for t in CONF_THERMOSTAT_TYPES if t != CONF_THERMOSTAT_CENTRAL_CONFIG]
            schema = vol.Schema(
                {
                    vol.Required(CONF_THERMOSTAT_TYPE, default=CONF_THERMOSTAT_SWITCH): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=available_types,
                            translation_key="thermostat_type",
                            mode="list",
                        )
                    )
                }
            )
        else:
            schema = STEP_USER_DATA_SCHEMA

        return await self.generic_step("user", schema, user_input, self.async_step_menu)

    async def async_step_configuration_not_complete(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """A fake step to handle the incomplete configuration flow"""
        return await self.async_step_menu(user_input)

    async def async_step_menu(self, user_input: dict | None = None) -> FlowResult:
        """Handle the flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_menu user_input=%s", user_input)

        is_central_config = self._infos.get(CONF_THERMOSTAT_TYPE) == CONF_THERMOSTAT_CENTRAL_CONFIG

        menu_options = ["main", "features"]
        if not is_central_config:
            menu_options.append("type")

        if (
            self._infos.get(CONF_PROP_FUNCTION) == PROPORTIONAL_FUNCTION_TPI
            or is_central_config
            or self.is_valve_regulation_selected(self._infos)
        ):
            menu_options.append("tpi")

        if self._infos.get(CONF_THERMOSTAT_TYPE) in [
            CONF_THERMOSTAT_SWITCH,
            CONF_THERMOSTAT_VALVE,
            CONF_THERMOSTAT_CLIMATE,
        ]:
            menu_options.append("presets")

        if is_central_config and self._infos.get(CONF_USE_CENTRAL_BOILER_FEATURE, False) is True:
            menu_options.append("central_boiler")

        if is_central_config:
            menu_options.append("heating_orchestration")
            menu_options.append("heating_pdc")

        if self._infos.get(CONF_USE_WINDOW_FEATURE, False) is True:
            menu_options.append("window")

        if self._infos.get(CONF_USE_MOTION_FEATURE, False) is True:
            menu_options.append("motion")

        if self._infos.get(CONF_USE_POWER_FEATURE, False) is True:
            menu_options.append("power")

        if self._infos.get(CONF_USE_PRESENCE_FEATURE, False) is True:
            menu_options.append("presence")

        if (
            self._infos.get(CONF_USE_AUTO_START_STOP_FEATURE, False) is True
            and self._infos[CONF_THERMOSTAT_TYPE]
            in [
                CONF_THERMOSTAT_CLIMATE,
            ]
            and not self.is_valve_regulation_selected(self._infos)
        ):
            menu_options.append("auto_start_stop")

        if self.is_valve_regulation_selected(self._infos):
            menu_options.append("valve_regulation")

        if self._infos.get(CONF_SYNC_DEVICE_INTERNAL_TEMP, False) is True:
            menu_options.append("sync_device_internal_temp")

        menu_options.append("advanced")
        menu_options.append("lock")
        if not is_central_config:
            menu_options.append("humidity")

        # Add heating failure detection menu if feature is enabled
        if self._infos.get(CONF_USE_HEATING_FAILURE_DETECTION_FEATURE, False) is True:
            menu_options.append("heating_failure_detection")

        if self.check_config_complete(self._infos):
            menu_options.append("finalize")
        else:
            _LOGGER.info("The configuration is not terminated")
            menu_options.append("configuration_not_complete")

        return self.async_show_menu(
            step_id="menu",
            menu_options=menu_options,
            description_placeholders=self._placeholders,
        )

    async def async_step_main(self, user_input: dict | None = None) -> FlowResult:
        """Handle the flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_main user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            self._infos[CONF_NAME] = CENTRAL_CONFIG_NAME
            schema = STEP_CENTRAL_MAIN_DATA_SCHEMA
        else:
            schema = STEP_MAIN_DATA_SCHEMA

            if (
                user_input
                and user_input.get(CONF_USE_MAIN_CENTRAL_CONFIG, False) is False
            ):
                if user_input and self._infos.get(COMES_FROM) == "async_step_spec_main":
                    schema = STEP_CENTRAL_MAIN_DATA_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_main

        # Add default values for temperature if not set
        if self._infos.get(CONF_TEMP_MIN) is None:
            # We use the system default unit
            unit = self.hass.config.units.temperature_unit
            if unit == UnitOfTemperature.FAHRENHEIT:
                self._infos[CONF_TEMP_MIN] = 45
                self._infos[CONF_TEMP_MAX] = 95
                self._infos[CONF_STEP_TEMPERATURE] = 1.0
            else:
                self._infos[CONF_TEMP_MIN] = 7
                self._infos[CONF_TEMP_MAX] = 35
                self._infos[CONF_STEP_TEMPERATURE] = 0.1

        return await self.generic_step("main", schema, user_input, next_step)

    async def async_step_spec_main(self, user_input: dict | None = None) -> FlowResult:
        """Handle the specific main flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_spec_main user_input=%s", user_input)

        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_MAIN_DATA_SCHEMA
        else:
            schema = STEP_CENTRAL_SPEC_MAIN_DATA_SCHEMA
        next_step = self.async_step_menu

        self._infos[COMES_FROM] = "async_step_spec_main"

        # This will return to async_step_main (to keep the "main" step)
        return await self.generic_step("main", schema, user_input, next_step)

    async def async_step_central_boiler(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the central boiler flow steps"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_central_boiler user_input=%s", user_input
        )

        schema = STEP_CENTRAL_BOILER_SCHEMA
        next_step = self.async_step_menu

        return await self.generic_step("central_boiler", schema, user_input, next_step)

    # ----------------------------------------------------------------------
    # Boiler orchestration (M2-A observe, M2-B control). The section is stored
    # nested in the entry data, so the generic flat merge is not used.
    # ----------------------------------------------------------------------

    def _ho_section(self) -> dict:
        """A copy of the stored orchestration section (never the entry's own dict)."""
        section = self._infos.get(CONF_HEATING_ORCHESTRATION)
        return copy.deepcopy(dict(section)) if isinstance(section, Mapping) else {}

    def _ho_check(self, section: dict, field_keys) -> dict:
        """Validate a candidate section; return the flow errors (empty when valid)."""
        try:
            config = parse_orchestration_config(section)
        except OrchestrationConfigError as err:
            return {(err.key if err.key in field_keys else "base"): f"ho_{err.code}"}
        legacy = (config.legacy_cycle_entity_id,) if config.legacy_cycle_entity_id else ()
        for entity_id in config.configured_entity_ids() + legacy + config.external_owner_entity_ids:
            if self.hass.states.get(entity_id) is None:
                _LOGGER.error("Entity id %s doesn't have any state. We cannot use it in the boiler orchestration", entity_id)
                return {"base": "unknown_entity"}
        return {}

    def _ho_rooms_placeholders(self) -> dict:
        rooms = self._ho_section().get(CONF_HO_ROOMS) or []
        text = ", ".join(f"{room.get(CONF_HO_ROOM_KEY)} ({room.get(CONF_HO_ROOM_CLIMATE)})" for room in rooms if isinstance(room, Mapping))
        return {**self._placeholders, "rooms": text or "-"}

    async def async_step_heating_orchestration(self, user_input: dict | None = None) -> FlowResult:
        """Central entities of the boiler orchestration (disabled, observe, and control from the options flow)."""
        _LOGGER.debug("Into ConfigFlow.async_step_heating_orchestration user_input=%s", user_input)
        schema = STEP_CENTRAL_HEATING_ORCHESTRATION_OPTIONS_SCHEMA if self._ho_allow_control else STEP_CENTRAL_HEATING_ORCHESTRATION_SCHEMA
        section = self._ho_section()
        errors: dict = {}
        defaults = dict(section)
        if user_input is not None:
            defaults.update(user_input)
            # The confirmation is never carried over: any change asks for it again.
            candidate = {key: value for key, value in user_input.items() if value not in (None, "", [])}
            if section.get(CONF_HO_ROOMS):
                candidate[CONF_HO_ROOMS] = section[CONF_HO_ROOMS]
            # The PDC part of the section is edited by its own steps: it is carried over untouched.
            # The PDC confirmation is carried over too: editing the boiler does not change the PDC
            # configuration, so it must not ask for the PDC confirmation again.
            for key in (CONF_HO_PDC_MODE, CONF_HO_PDC_RUNTIME, CONF_HO_PDC_CONTROL_CONFIRMED, "pdc_handover_confirmed"):
                if key in section:
                    candidate[key] = section[key]
            mode = candidate.get(CONF_HO_MODE)
            if mode == HO_MODE_CONTROL and candidate.get("native_boiler_inputs") is True:
                candidate.setdefault(CONF_HO_EXTERNAL_OWNERS, [])
            if mode == HO_MODE_CONTROL and not self._ho_allow_control:
                errors = {CONF_HO_MODE: "ho_unsupported_mode"}
            elif mode != HO_MODE_DISABLED:
                # Validate as if confirmed: the confirmation is the next step.
                checked = {**candidate, CONF_HO_CONTROL_CONFIRMED: True} if mode == HO_MODE_CONTROL else candidate
                errors = self._ho_check(checked, {key.schema for key in schema.schema})
            if not errors:
                self._infos[CONF_HEATING_ORCHESTRATION] = candidate
                if mode in (HO_MODE_CONTROL, HO_MODE_OBSERVE):
                    return await self.async_step_heating_orchestration_rooms()
                return await self.async_step_menu()
        return self.async_show_form(
            step_id="heating_orchestration",
            data_schema=add_suggested_values_to_schema(schema, defaults),
            errors=errors,
            description_placeholders=self._placeholders,
        )

    def _ho_control_placeholders(self) -> dict:
        """Current state of the external controllers and of the master, for the confirmation text."""
        section = self._ho_section()
        owners = []
        for entity_id in section.get(CONF_HO_EXTERNAL_OWNERS) or []:
            state = self.hass.states.get(entity_id)
            owners.append(f"{entity_id} ({state.state if state is not None else 'missing'})")
        return {**self._placeholders, "owners": ", ".join(owners) or "-", "master": str(section.get(CONF_HO_MASTER) or "-")}

    async def async_step_heating_orchestration_control_confirm(self, user_input: dict | None = None) -> FlowResult:
        """Explicit confirmation that lets the integration command the boiler master.

        Nothing is stored as ``control`` without it. The external controllers may
        still be active when the mode is confirmed: until all of them are off
        the controller stays blocked and sends nothing.
        """
        if not self._ho_allow_control:
            return await self.async_step_menu()
        errors: dict = {}
        if user_input is not None:
            if user_input.get(CONF_HO_CONTROL_CONFIRM) is True:
                section = self._ho_section()
                section[CONF_HO_CONTROL_CONFIRMED] = True
                section["boiler_handover_confirmed"] = True
                errors = self._ho_check(section, set())
                if not errors:
                    self._infos[CONF_HEATING_ORCHESTRATION] = section
                    return await self.async_step_heating_orchestration_rooms()
            else:
                errors = {CONF_HO_CONTROL_CONFIRM: "ho_control_not_confirmed"}
        return self.async_show_form(
            step_id="heating_orchestration_control_confirm",
            data_schema=STEP_HEATING_ORCHESTRATION_CONTROL_CONFIRM_SCHEMA,
            errors=errors,
            description_placeholders=self._ho_control_placeholders(),
        )

    async def async_step_heating_orchestration_rooms(self, user_input: dict | None = None) -> FlowResult:
        """Menu of the room list of the boiler orchestration."""
        options = ["heating_orchestration_add_room"]
        if self._ho_section().get(CONF_HO_ROOMS):
            options.append("heating_orchestration_remove_room")
        options.append("heating_orchestration_rooms_done")
        return self.async_show_menu(step_id="heating_orchestration_rooms", menu_options=options, description_placeholders=self._ho_rooms_placeholders())

    async def async_step_heating_orchestration_rooms_done(self, user_input: dict | None = None) -> FlowResult:
        """Confirm the final room bindings before granting control."""
        section = self._ho_section()
        if section.get(CONF_HO_MODE) == HO_MODE_CONTROL and section.get(CONF_HO_CONTROL_CONFIRMED) is not True:
            return await self.async_step_heating_orchestration_control_confirm()
        return await self.async_step_menu()

    async def async_step_heating_orchestration_add_room(self, user_input: dict | None = None) -> FlowResult:
        """Add one room (VTherm, optional pilot filter and PDC bindings)."""
        schema = STEP_HEATING_ORCHESTRATION_ROOM_SCHEMA
        errors: dict = {}
        defaults: dict = {}
        if user_input is not None:
            defaults = dict(user_input)
            room: dict = {
                CONF_HO_ROOM_KEY: user_input.get(CONF_HO_ROOM_KEY),
                CONF_HO_ROOM_CLIMATE: user_input.get(CONF_HO_ROOM_CLIMATE),
                CONF_HO_ROOM_PILOT_FILTER: bool(user_input.get(CONF_HO_ROOM_PILOT_FILTER, False)),
            }
            for key in ("scheduler_entity_ids", "program_owner_entity_ids", "workday_entity_id"):
                if user_input.get(key):
                    room[key] = user_input[key]
            if user_input.get(CONF_HO_PDC_SPLIT) or user_input.get(CONF_HO_PDC_SESSION):
                room[CONF_HO_ROOM_PDC] = {
                    CONF_HO_PDC_SPLIT: user_input.get(CONF_HO_PDC_SPLIT),
                    CONF_HO_PDC_SESSION: user_input.get(CONF_HO_PDC_SESSION),
                }
            section = self._ho_section()
            section[CONF_HO_ROOMS] = list(section.get(CONF_HO_ROOMS) or []) + [room]
            checked = {**section, CONF_HO_CONTROL_CONFIRMED: True} if section.get(CONF_HO_MODE) == HO_MODE_CONTROL else section
            errors = self._ho_check(checked, {key.schema for key in schema.schema})
            if not errors:
                section.pop(CONF_HO_CONTROL_CONFIRMED, None)
                self._infos[CONF_HEATING_ORCHESTRATION] = section
                return await self.async_step_heating_orchestration_rooms()
        return self.async_show_form(
            step_id="heating_orchestration_add_room",
            data_schema=add_suggested_values_to_schema(schema, defaults),
            errors=errors,
            description_placeholders=self._ho_rooms_placeholders(),
        )

    async def async_step_heating_orchestration_remove_room(self, user_input: dict | None = None) -> FlowResult:
        """Remove rooms from the list."""
        section = self._ho_section()
        rooms = [room for room in (section.get(CONF_HO_ROOMS) or []) if isinstance(room, Mapping)]
        keys = [room.get(CONF_HO_ROOM_KEY) for room in rooms]
        if user_input is not None:
            removed = set(user_input.get(CONF_HO_ROOMS_TO_REMOVE) or [])
            section[CONF_HO_ROOMS] = [room for room in rooms if room.get(CONF_HO_ROOM_KEY) not in removed]
            section.pop(CONF_HO_CONTROL_CONFIRMED, None)
            section.pop("boiler_handover_confirmed", None)
            self._infos[CONF_HEATING_ORCHESTRATION] = section
            return await self.async_step_heating_orchestration_rooms()
        schema = vol.Schema({vol.Optional(CONF_HO_ROOMS_TO_REMOVE, default=[]): selector.SelectSelector(selector.SelectSelectorConfig(options=keys, multiple=True, mode=selector.SelectSelectorMode.LIST))})
        return self.async_show_form(step_id="heating_orchestration_remove_room", data_schema=schema, description_placeholders=self._ho_rooms_placeholders())

    # ----------------------------------------------------------------------
    # PDC (heat pump) runtime: stored in the same
    # section as the boiler orchestration (``pdc_mode`` + ``pdc_runtime``), with its
    # own mode. ``control`` is not selectable and is refused by the parser.
    # ----------------------------------------------------------------------

    def _pdc_runtime(self) -> dict:
        """A copy of the stored PDC sub-section."""
        runtime = self._ho_section().get(CONF_HO_PDC_RUNTIME)
        return copy.deepcopy(dict(runtime)) if isinstance(runtime, Mapping) else {}

    def _pdc_store(self, mode: str, runtime: dict) -> None:
        section = self._ho_section()
        section[CONF_HO_PDC_MODE] = mode
        section[CONF_HO_PDC_RUNTIME] = runtime
        # Any change asks for the confirmation again: it is never carried over.
        section.pop(CONF_HO_PDC_CONTROL_CONFIRMED, None)
        section.pop("pdc_handover_confirmed", None)
        self._infos[CONF_HEATING_ORCHESTRATION] = section

    def _pdc_check(self, runtime: dict, field_keys, *, mode: str = HO_MODE_OBSERVE, confirmed: bool = False) -> dict:
        """Validate a candidate PDC sub-section; return the flow errors (empty when valid)."""
        candidate = {**runtime, CONF_HO_MODE: mode}
        if confirmed:
            candidate[CONF_HO_CONTROL_CONFIRMED] = True
        try:
            config = parse_pdc_config(candidate, allow_control=self._pdc_allow_control and mode == HO_MODE_CONTROL)
        except PdcConfigError as err:
            return {(err.key if err.key in field_keys else "base"): f"pdc_{err.code}"}
        for entity_id in config.configured_entity_ids():
            if self.hass.states.get(entity_id) is None:
                _LOGGER.error("Entity id %s doesn't have any state. We cannot use it in the PDC orchestration", entity_id)
                return {"base": "unknown_entity"}
        return {}

    def _pdc_rooms_placeholders(self) -> dict:
        rooms = self._pdc_runtime().get(CONF_HO_ROOMS) or []
        text = ", ".join(f"{room.get(CONF_HO_ROOM_KEY)} ({room.get('split_entity_id')})" for room in rooms if isinstance(room, Mapping))
        return {**self._placeholders, "rooms": text or "-"}

    async def async_step_heating_pdc(self, user_input: dict | None = None) -> FlowResult:
        """Mode (disabled, observe, and control when the release gate allows it) and shared entities."""
        _LOGGER.debug("Into ConfigFlow.async_step_heating_pdc user_input=%s", user_input)
        allowed_modes = [*HO_PDC_SELECTABLE_MODES, HO_MODE_CONTROL] if self._pdc_allow_control else list(HO_PDC_SELECTABLE_MODES)
        schema = build_step_heating_pdc_schema(allowed_modes)
        section = self._ho_section()
        runtime = self._pdc_runtime()
        errors: dict = {}
        default_mode = section.get(CONF_HO_PDC_MODE, "disabled")
        if default_mode == HO_MODE_CONTROL and not self._pdc_allow_control:
            # A stored ``control`` of a release where it is not offered is shown as observe:
            # ``async_finalize`` declasses it on save.
            default_mode = HO_MODE_OBSERVE
        defaults = {CONF_HO_PDC_MODE: default_mode, **runtime}
        if user_input is not None:
            defaults.update(user_input)
            mode = user_input.get(CONF_HO_PDC_MODE)
            if mode not in allowed_modes:
                errors = {CONF_HO_PDC_MODE: "pdc_control_not_available" if mode == HO_MODE_CONTROL else "pdc_unsupported_mode"}
            else:
                for key in ("power_entity_id", CONF_HO_CENTRAL_MODE, "outdoor_entity_id", "outdoor_min_c"):
                    if user_input.get(key) in (None, ""):
                        runtime.pop(key, None)
                    else:
                        runtime[key] = user_input[key]
                if mode in (HO_MODE_OBSERVE, HO_MODE_CONTROL):
                    missing = [key for key in ("power_entity_id", CONF_HO_CENTRAL_MODE) if not runtime.get(key)]
                    if missing:
                        errors = {missing[0]: "pdc_required"}
                    else:
                        for key in ("power_entity_id", CONF_HO_CENTRAL_MODE):
                            if self.hass.states.get(runtime[key]) is None:
                                errors = {"base": "unknown_entity"}
                        outdoor, minimum = runtime.get("outdoor_entity_id"), runtime.get("outdoor_min_c")
                        if (outdoor is None) != (minimum is None):
                            errors = {"outdoor_entity_id" if outdoor is None else "outdoor_min_c": "pdc_required"}
                        elif outdoor is not None and self.hass.states.get(outdoor) is None:
                            errors = {"outdoor_entity_id": "unknown_entity"}
                if not errors:
                    self._pdc_store(mode, runtime)
                    if mode in (HO_MODE_OBSERVE, HO_MODE_CONTROL):
                        return await self.async_step_heating_pdc_rooms()
                    return await self.async_step_menu()
        return self.async_show_form(
            step_id="heating_pdc",
            data_schema=add_suggested_values_to_schema(schema, defaults),
            errors=errors,
            description_placeholders=self._placeholders,
        )

    async def async_step_heating_pdc_rooms(self, user_input: dict | None = None) -> FlowResult:
        """Menu of the room list of the PDC orchestration."""
        options = ["heating_pdc_add_room"]
        if self._pdc_runtime().get(CONF_HO_ROOMS):
            options.append("heating_pdc_remove_room")
        options.append("heating_pdc_rooms_done")
        return self.async_show_menu(step_id="heating_pdc_rooms", menu_options=options, description_placeholders=self._pdc_rooms_placeholders())

    async def async_step_heating_pdc_rooms_done(self, user_input: dict | None = None) -> FlowResult:
        """Back to the main menu; observe/control without any room is not saved as a silent no-op.

        A ``control`` section needs the explicit confirmation before it is left: any room
        change drops it, so the user confirms again on the final configuration.
        """
        section = self._ho_section()
        mode = section.get(CONF_HO_PDC_MODE)
        if mode in (HO_MODE_OBSERVE, HO_MODE_CONTROL) and not self._pdc_runtime().get(CONF_HO_ROOMS):
            return await self.async_step_heating_pdc_rooms()
        if mode == HO_MODE_CONTROL and section.get(CONF_HO_PDC_CONTROL_CONFIRMED) is not True:
            return await self.async_step_heating_pdc_control_confirm()
        return await self.async_step_menu()

    async def async_step_heating_pdc_control_confirm(self, user_input: dict | None = None) -> FlowResult:
        """Explicit confirmation of the PDC ``control`` mode.

        The external owners may still be on when the mode is confirmed: until every one
        of them is exactly ``off`` the controller stays blocked and sends nothing. The
        fork never switches an external owner off by itself.
        """
        if not self._pdc_allow_control:
            return await self.async_step_menu()
        section = self._ho_section()
        if section.get(CONF_HO_PDC_MODE) != HO_MODE_CONTROL:
            return await self.async_step_menu()
        errors: dict = {}
        if user_input is not None:
            if user_input.get(CONF_HO_PDC_CONTROL_CONFIRM) is True:
                section[CONF_HO_PDC_CONTROL_CONFIRMED] = True
                section["pdc_handover_confirmed"] = True
                errors = self._pdc_check(self._pdc_runtime(), {CONF_HO_PDC_CONTROL_CONFIRM}, mode=HO_MODE_CONTROL, confirmed=True)
                if not errors:
                    self._infos[CONF_HEATING_ORCHESTRATION] = section
                    return await self.async_step_menu()
                section.pop(CONF_HO_PDC_CONTROL_CONFIRMED, None)  # never leave a half confirmation
            else:
                errors = {CONF_HO_PDC_CONTROL_CONFIRM: "pdc_control_not_confirmed"}
        return self.async_show_form(
            step_id="heating_pdc_control_confirm",
            data_schema=STEP_HEATING_PDC_CONTROL_CONFIRM_SCHEMA,
            errors=errors,
            description_placeholders=self._pdc_control_placeholders(),
        )

    def _pdc_control_placeholders(self) -> dict:
        rooms = self._pdc_runtime().get(CONF_HO_ROOMS) or []
        parts = []
        for room in rooms:
            if isinstance(room, Mapping):
                owners = room.get(PDC_KEY_EXTERNAL_OWNERS) or []
                parts.append(f"{room.get(CONF_HO_ROOM_KEY)}: {', '.join(owners) if owners else '-'}")
        return {**self._placeholders, "rooms": "; ".join(parts) or "-"}

    async def async_step_heating_pdc_add_room(self, user_input: dict | None = None) -> FlowResult:
        """Add one PDC room: radiator VTherm and valve, temperature, window, split, PDC VTherm and the helpers."""
        schema = STEP_HEATING_PDC_ROOM_SCHEMA
        mode = self._ho_section().get(CONF_HO_PDC_MODE, HO_MODE_OBSERVE)
        if mode == HO_MODE_CONTROL:
            schema = schema.extend({vol.Required(PDC_KEY_EXTERNAL_OWNERS): schema.schema[PDC_KEY_EXTERNAL_OWNERS]})
        errors: dict = {}
        # a room removed in this same options session suggests its values: editing is remove + add
        removed = getattr(self, "_pdc_removed", [])
        defaults: dict = dict(removed[-1]) if removed else {}
        if user_input is not None:
            defaults = dict(user_input)
            room = {key: value for key, value in user_input.items() if value not in (None, "", [])}
            # Only a real declaration is stored: observe never writes an empty list on the
            # operator's behalf, otherwise a later switch to control would find the owners
            # "declared" (as []) although nobody ever declared them.
            owners = list(user_input.get(PDC_KEY_EXTERNAL_OWNERS) or [])
            if owners or (mode == HO_MODE_CONTROL and PDC_KEY_EXTERNAL_OWNERS in user_input):
                room[PDC_KEY_EXTERNAL_OWNERS] = owners
            runtime = self._pdc_runtime()
            runtime[CONF_HO_ROOMS] = list(runtime.get(CONF_HO_ROOMS) or []) + [room]
            errors = self._pdc_check(runtime, {key.schema for key in schema.schema}, mode=mode, confirmed=mode == HO_MODE_CONTROL)
            if not errors:
                self._pdc_store(mode, runtime)
                self._pdc_removed = [item for item in removed if item.get(CONF_HO_ROOM_KEY) != room.get(CONF_HO_ROOM_KEY)]
                return await self.async_step_heating_pdc_rooms()
        return self.async_show_form(
            step_id="heating_pdc_add_room",
            data_schema=add_suggested_values_to_schema(schema, defaults),
            errors=errors,
            description_placeholders=self._pdc_rooms_placeholders(),
        )

    async def async_step_heating_pdc_remove_room(self, user_input: dict | None = None) -> FlowResult:
        """Remove PDC rooms from the list."""
        runtime = self._pdc_runtime()
        rooms = [room for room in (runtime.get(CONF_HO_ROOMS) or []) if isinstance(room, Mapping)]
        keys = [room.get(CONF_HO_ROOM_KEY) for room in rooms]
        if user_input is not None:
            removed = set(user_input.get(CONF_HO_PDC_ROOMS_TO_REMOVE) or [])
            self._pdc_removed = getattr(self, "_pdc_removed", []) + [dict(room) for room in rooms if room.get(CONF_HO_ROOM_KEY) in removed]
            runtime[CONF_HO_ROOMS] = [room for room in rooms if room.get(CONF_HO_ROOM_KEY) not in removed]
            self._pdc_store(self._ho_section().get(CONF_HO_PDC_MODE, HO_MODE_OBSERVE), runtime)
            return await self.async_step_heating_pdc_rooms()
        schema = vol.Schema({vol.Optional(CONF_HO_PDC_ROOMS_TO_REMOVE, default=[]): selector.SelectSelector(selector.SelectSelectorConfig(options=keys, multiple=True, mode=selector.SelectSelectorMode.LIST))})
        return self.async_show_form(step_id="heating_pdc_remove_room", data_schema=schema, description_placeholders=self._pdc_rooms_placeholders())

    async def async_step_type(self, user_input: dict | None = None) -> FlowResult:
        """Handle the Type flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_type user_input=%s", user_input)

        if user_input is not None and not user_input.get(CONF_AVATTO_ROOM_CONTROL):
            # Keep the opt-in flag absent for existing and newly configured standard thermostats.
            user_input = {key: value for key, value in user_input.items() if key != CONF_AVATTO_ROOM_CONTROL}

        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_VALVE:
            values = user_input if user_input is not None else self._infos
            if CONF_OPENING_THRESHOLD_DEGREE in values:
                regulation_threshold = values.get(CONF_AUTO_REGULATION_DTEMP, 0)
                values[CONF_OPENING_THRESHOLD_DEGREE] = max(values[CONF_OPENING_THRESHOLD_DEGREE], regulation_threshold)

        if (
            self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CLIMATE
            and user_input is not None
            and not self.is_valve_regulation_selected(user_input)
        ):
            # Remove TPI info
            for key in [
                CONF_PROP_FUNCTION,
                CONF_TPI_COEF_INT,
                CONF_TPI_COEF_EXT,
                CONF_OFFSET_CALIBRATION_LIST,
                CONF_OPENING_DEGREE_LIST,
                CONF_CLOSING_DEGREE_LIST,
            ]:
                if self._infos.get(key):
                    del self._infos[key]

        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_SWITCH:
            return await self.generic_step(
                "type", build_step_thermostat_switch_schema(), user_input, self.async_step_menu
            )
        elif self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_VALVE:
            return await self.generic_step(
                "type", build_step_thermostat_valve_schema(), user_input, self.async_step_menu
            )
        else:
            return await self.generic_step(
                "type",
                STEP_THERMOSTAT_CLIMATE,
                user_input,
                self.async_step_menu,
            )

    async def async_step_features(self, user_input: dict | None = None) -> FlowResult:
        """Handle the Type flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_features user_input=%s", user_input)

        schema = STEP_FEATURES_DATA_SCHEMA
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_FEATURES_DATA_SCHEMA
        elif self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CLIMATE and not self.is_valve_regulation_selected(self._infos):
            schema = STEP_CLIMATE_FEATURES_DATA_SCHEMA
        elif self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CLIMATE and self.is_valve_regulation_selected(self._infos):
            schema = STEP_CLIMATE_VALVE_FEATURES_DATA_SCHEMA

        return await self.generic_step(
            "features",
            schema,
            user_input,
            self.async_step_menu,
        )

    async def async_step_auto_start_stop(self, user_input: dict | None = None) -> FlowResult:
        """ Handle the Auto start stop step"""
        _LOGGER.debug("Into ConfigFlow.async_step_auto_start_stop user_input=%s", user_input)

        schema = STEP_AUTO_START_STOP
        self._infos[COMES_FROM] = None
        next_step = self.async_step_menu

        return await self.generic_step("auto_start_stop", schema, user_input, next_step)

    async def async_step_valve_regulation(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the valve regulation configuration step"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_valve_regulation user_input=%s", user_input
        )

        values = user_input if user_input is not None else self._infos
        if CONF_OPENING_THRESHOLD_DEGREE in values:
            regulation_threshold = self._infos.get(CONF_AUTO_REGULATION_DTEMP, 0)
            values[CONF_OPENING_THRESHOLD_DEGREE] = max(values[CONF_OPENING_THRESHOLD_DEGREE], regulation_threshold)

        schema = build_step_valve_regulation_schema()
        self._infos[COMES_FROM] = None
        next_step = self.async_step_menu

        return await self.generic_step(
            "valve_regulation", schema, user_input, next_step
        )

    async def async_step_sync_device_internal_temp(self, user_input: dict | None = None) -> FlowResult:
        """Handle the synchronize device internal temperature configuration step"""
        _LOGGER.debug("Into ConfigFlow.async_step_sync_device_internal_temp user_input=%s", user_input)

        schema = STEP_SYNC_DEVICE_INTERNAL_TEMP
        self._infos[COMES_FROM] = None
        next_step = self.async_step_menu

        return await self.generic_step("sync_device_internal_temp", schema, user_input, next_step)

    async def async_step_humidity(self, user_input: dict | None = None) -> FlowResult:
        """Handle the optional external humidity sensor configuration."""
        _LOGGER.debug("Into ConfigFlow.async_step_humidity user_input=%s", user_input)

        if user_input is not None and not user_input.get(CONF_USE_HUMIDITY_FEATURE):
            user_input = user_input.copy()
            user_input.pop(CONF_HUMIDITY_SENSOR, None)

        candidates = find_humidity_sensor_candidates(self.hass, self._infos.get(CONF_TEMP_SENSOR))
        detected_sensor = candidates[0] if candidates else None
        self._placeholders["humidity_detected"] = detected_sensor or "none"
        schema = STEP_HUMIDITY_DATA_SCHEMA
        if user_input is None and self._infos.get(CONF_HUMIDITY_SENSOR) is None:
            schema = add_suggested_values_to_schema(schema, {CONF_HUMIDITY_SENSOR: detected_sensor})

        return await self.generic_step("humidity", schema, user_input, self.async_step_menu)

    async def async_step_tpi(self, user_input: dict | None = None) -> FlowResult:
        """Handle the TPI flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_tpi user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_TPI_DATA_SCHEMA_CENTRAL
        else:
            schema = STEP_TPI_DATA_SCHEMA

            if user_input:
                if user_input.get(CONF_USE_TPI_CENTRAL_CONFIG, False) is False:
                    if self._infos.get(COMES_FROM) == "async_step_spec_tpi":
                        schema = STEP_CENTRAL_TPI_DATA_SCHEMA
                        del self._infos[COMES_FROM]
                        if user_input.get(CONF_AUTO_TPI_MODE) is True:
                            next_step = self.async_step_auto_tpi_configuration
                    else:
                        next_step = self.async_step_spec_tpi
                elif user_input.get(CONF_AUTO_TPI_MODE) is True:
                    next_step = self.async_step_auto_tpi_configuration

        return await self.generic_step("tpi", schema, user_input, next_step)

    async def async_step_spec_tpi(self, user_input: dict | None = None) -> FlowResult:
        """Handle the specific TPI flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_spec_tpi user_input=%s", user_input)

        schema = STEP_CENTRAL_TPI_DATA_SCHEMA
        self._infos[COMES_FROM] = "async_step_spec_tpi"
        next_step = self.async_step_menu

        if user_input and user_input.get(CONF_AUTO_TPI_MODE) is True:
            next_step = self.async_step_auto_tpi_configuration

        return await self.generic_step("tpi", schema, user_input, next_step)

    async def async_step_auto_tpi_configuration(self, user_input: dict | None = None) -> FlowResult:
        """Handle the Auto TPI configuration step"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_auto_tpi_configuration user_input=%s", user_input
        )
        schema = STEP_AUTO_TPI_CONFIGURATION_SCHEMA

        # Logic for next step
        next_step = self._step_auto_tpi_after_configuration

        # Update placeholders with unit
        self._placeholders["temperature_unit"] = self.hass.config.units.temperature_unit
        self._placeholders["unit"] = self.hass.config.units.temperature_unit

        if user_input is not None:
            new_type = user_input.get(CONF_AUTO_TPI_LEARNING_TYPE)
            old_type = self._infos.get(CONF_AUTO_TPI_LEARNING_TYPE)
            if new_type != old_type:
                self._learning_type_changed = True

        return await self.generic_step("auto_tpi_configuration", schema, user_input, next_step)

    async def _step_auto_tpi_after_configuration(self, user_input: dict | None = None) -> FlowResult:
        """Logic after step 1"""
        # Apply defaults if learning type changed or method not set
        if getattr(self, "_learning_type_changed", False) or self._infos.get(CONF_AUTO_TPI_CALCULATION_METHOD) is None:
            self._apply_learning_type_defaults()
            self._learning_type_changed = False

        if self._infos.get(CONF_AUTO_TPI_ENABLE_ADVANCED_SETTINGS, False):
            # Direct jump to method step
            if self._infos.get(CONF_AUTO_TPI_CALCULATION_METHOD) == AUTO_TPI_METHOD_EMA:
                return await self.async_step_auto_tpi_ema_settings()
            else:
                return await self.async_step_auto_tpi_avg_settings()
        else:
            return await self.async_step_menu()

    def _apply_learning_type_defaults(self):
        """Apply defaults based on learning type"""
        learning_type = self._infos.get(CONF_AUTO_TPI_LEARNING_TYPE)

        if learning_type == AUTO_TPI_LEARNING_TYPE_DISCOVERY:
            # Discovery -> Weighted Average, Weight 1
            self._infos[CONF_AUTO_TPI_CALCULATION_METHOD] = AUTO_TPI_METHOD_AVG
            self._infos[CONF_AUTO_TPI_AVG_INITIAL_WEIGHT] = 1
        elif learning_type == AUTO_TPI_LEARNING_TYPE_FINE_TUNING:
            # Fine Tuning -> EMA, Alpha 0.08, Decay 0.12
            self._infos[CONF_AUTO_TPI_CALCULATION_METHOD] = AUTO_TPI_METHOD_EMA
            self._infos[CONF_AUTO_TPI_EMA_ALPHA] = 0.08
            self._infos[CONF_AUTO_TPI_EMA_DECAY_RATE] = 0.12

    async def async_step_auto_tpi_avg_settings(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the Auto TPI average settings step"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_auto_tpi_avg_settings user_input=%s", user_input
        )
        schema = STEP_AUTO_TPI_AVG_SETTINGS_SCHEMA
        next_step = self.async_step_menu

        # Update placeholders with unit
        self._placeholders["temperature_unit"] = self.hass.config.units.temperature_unit
        self._placeholders["unit"] = self.hass.config.units.temperature_unit

        return await self.generic_step("auto_tpi_avg_settings", schema, user_input, next_step)

    async def async_step_auto_tpi_ema_settings(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the Auto TPI EMA settings step"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_auto_tpi_ema_settings user_input=%s", user_input
        )
        schema = STEP_AUTO_TPI_EMA_SETTINGS_SCHEMA
        next_step = self.async_step_menu
        return await self.generic_step("auto_tpi_ema_settings", schema, user_input, next_step)

    async def async_step_presets(self, user_input: dict | None = None) -> FlowResult:
        """Handle the presets flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_presets user_input=%s", user_input)

        next_step = self.async_step_menu  # advanced
        schema = STEP_PRESETS_DATA_SCHEMA

        # In Central config -> display the next step immedialty
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            # Call directly the next step, we have nothing to display here
            return await self.async_step_window()  #  = self.async_step_window

        return await self.generic_step("presets", schema, user_input, next_step)

    async def async_step_window(self, user_input: dict | None = None) -> FlowResult:
        """Handle the window  sensor flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_window user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_WINDOW_DATA_SCHEMA
        else:
            schema = STEP_WINDOW_DATA_SCHEMA

            if (
                user_input
                and user_input.get(CONF_USE_WINDOW_CENTRAL_CONFIG, False) is False
            ):
                if (
                    user_input
                    and self._infos.get(COMES_FROM) == "async_step_spec_window"
                ):
                    if self._infos.get(CONF_WINDOW_SENSOR) is not None:
                        schema = STEP_CENTRAL_WINDOW_WO_AUTO_DATA_SCHEMA
                    else:
                        schema = STEP_CENTRAL_WINDOW_DATA_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_window

        return await self.generic_step("window", schema, user_input, next_step)

    async def async_step_spec_window(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the specific window flow steps"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_spec_window user_input=%s", user_input
        )

        schema = STEP_CENTRAL_WINDOW_DATA_SCHEMA
        if self._infos.get(CONF_WINDOW_SENSOR) is not None:
            schema = STEP_CENTRAL_WINDOW_WO_AUTO_DATA_SCHEMA

        self._infos[COMES_FROM] = "async_step_spec_window"

        next_step = self.async_step_motion

        # This will return to async_step_main (to keep the "main" step)
        return await self.generic_step("window", schema, user_input, next_step)

    async def async_step_motion(self, user_input: dict | None = None) -> FlowResult:
        """Handle the window and motion sensor flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_motion user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_MOTION_DATA_SCHEMA
        else:
            schema = STEP_MOTION_DATA_SCHEMA

            if (
                user_input
                and user_input.get(CONF_USE_MOTION_CENTRAL_CONFIG, False) is False
            ):
                if (
                    user_input
                    and self._infos.get(COMES_FROM) == "async_step_spec_motion"
                ):
                    schema = STEP_CENTRAL_MOTION_DATA_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_motion

        return await self.generic_step("motion", schema, user_input, next_step)

    async def async_step_spec_motion(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the specific motion flow steps"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_spec_motion user_input=%s", user_input
        )

        schema = STEP_CENTRAL_MOTION_DATA_SCHEMA

        self._infos[COMES_FROM] = "async_step_spec_motion"

        next_step = self.async_step_menu

        # This will return to async_step_main (to keep the "main" step)
        return await self.generic_step("motion", schema, user_input, next_step)

    async def async_step_power(self, user_input: dict | None = None) -> FlowResult:
        """Handle the power management flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_power user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_POWER_DATA_SCHEMA
        else:
            schema = STEP_POWER_DATA_SCHEMA

            if (
                user_input
                and user_input.get(CONF_USE_POWER_CENTRAL_CONFIG, False) is False
            ):
                if (
                    user_input
                    and self._infos.get(COMES_FROM) == "async_step_spec_power"
                ):
                    schema = STEP_CENTRAL_POWER_DATA_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_power

        return await self.generic_step("power", schema, user_input, next_step)

    async def async_step_spec_power(self, user_input: dict | None = None) -> FlowResult:
        """Handle the specific power flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_spec_power user_input=%s", user_input)

        schema = STEP_NON_CENTRAL_POWER_DATA_SCHEMA

        self._infos[COMES_FROM] = "async_step_spec_power"

        next_step = self.async_step_menu

        # This will return to async_step_power (to keep the "power" step)
        return await self.generic_step("power", schema, user_input, next_step)

    async def async_step_presence(self, user_input: dict | None = None) -> FlowResult:
        """Handle the presence management flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_presence user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_PRESENCE_DATA_SCHEMA
        else:
            schema = STEP_PRESENCE_DATA_SCHEMA

            if (
                user_input
                and user_input.get(CONF_USE_PRESENCE_CENTRAL_CONFIG, False) is False
            ):
                if (
                    user_input
                    and self._infos.get(COMES_FROM) == "async_step_spec_presence"
                ):
                    schema = STEP_CENTRAL_PRESENCE_DATA_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_presence

        return await self.generic_step("presence", schema, user_input, next_step)

    async def async_step_spec_presence(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the specific power flow steps"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_spec_presence user_input=%s", user_input
        )

        schema = STEP_CENTRAL_PRESENCE_DATA_SCHEMA

        self._infos[COMES_FROM] = "async_step_spec_presence"

        next_step = self.async_step_menu

        # This will return to async_step_power (to keep the "power" step)
        return await self.generic_step("presence", schema, user_input, next_step)

    async def async_step_advanced(self, user_input: dict | None = None) -> FlowResult:
        """Handle the advanced parameter flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_advanced user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_ADVANCED_DATA_SCHEMA
        else:
            schema = STEP_ADVANCED_DATA_SCHEMA

            if (
                user_input
                and user_input.get(CONF_USE_ADVANCED_CENTRAL_CONFIG, False) is False
            ):
                if (
                    user_input
                    and self._infos.get(COMES_FROM) == "async_step_spec_advanced"
                ):
                    schema = STEP_CENTRAL_ADVANCED_DATA_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_advanced

        return await self.generic_step("advanced", schema, user_input, next_step)

    async def async_step_spec_advanced(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the specific advanced flow steps"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_spec_advanced user_input=%s", user_input
        )

        schema = STEP_CENTRAL_ADVANCED_DATA_SCHEMA

        self._infos[COMES_FROM] = "async_step_spec_advanced"

        next_step = self.async_step_advanced

        # This will return to async_step_presence (to keep the "presence" step)
        return await self.generic_step("advanced", schema, user_input, next_step)

    async def async_step_lock(self, user_input: dict | None = None) -> FlowResult:
        """Handle the lock flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_lock user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_LOCK_DATA_SCHEMA
        else:
            schema = STEP_LOCK_DATA_SCHEMA

            if (
                user_input
                and user_input.get(CONF_USE_LOCK_CENTRAL_CONFIG, False) is False
            ):
                if (
                    user_input
                    and self._infos.get(COMES_FROM) == "async_step_spec_lock"
                ):
                    schema = STEP_CENTRAL_LOCK_DATA_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_lock

        return await self.generic_step("lock", schema, user_input, next_step)

    async def async_step_spec_lock(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the specific lock flow steps"""
        _LOGGER.debug(
            "Into ConfigFlow.async_step_spec_lock user_input=%s", user_input
        )

        schema = STEP_CENTRAL_LOCK_DATA_SCHEMA

        self._infos[COMES_FROM] = "async_step_spec_lock"

        next_step = self.async_step_menu

        return await self.generic_step("lock", schema, user_input, next_step)

    async def async_step_heating_failure_detection(self, user_input: dict | None = None) -> FlowResult:
        """Handle the heating failure detection flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_heating_failure_detection user_input=%s", user_input)

        next_step = self.async_step_menu
        if self._infos[CONF_THERMOSTAT_TYPE] == CONF_THERMOSTAT_CENTRAL_CONFIG:
            schema = STEP_CENTRAL_HEATING_FAILURE_DETECTION_SCHEMA
        else:
            schema = STEP_HEATING_FAILURE_DETECTION_SCHEMA

            if user_input and user_input.get(CONF_USE_HEATING_FAILURE_DETECTION_CENTRAL_CONFIG, False) is False:
                if user_input and self._infos.get(COMES_FROM) == "async_step_spec_heating_failure_detection":
                    schema = STEP_CENTRAL_HEATING_FAILURE_DETECTION_SCHEMA
                    del self._infos[COMES_FROM]
                else:
                    next_step = self.async_step_spec_heating_failure_detection

        return await self.generic_step("heating_failure_detection", schema, user_input, next_step)

    async def async_step_spec_heating_failure_detection(self, user_input: dict | None = None) -> FlowResult:
        """Handle the specific heating failure detection flow steps"""
        _LOGGER.debug("Into ConfigFlow.async_step_spec_heating_failure_detection user_input=%s", user_input)

        # here we reuse the central schema because it is the same for non central config
        schema = STEP_CENTRAL_HEATING_FAILURE_DETECTION_SCHEMA

        self._infos[COMES_FROM] = "async_step_spec_heating_failure_detection"

        next_step = self.async_step_heating_failure_detection

        return await self.generic_step("heating_failure_detection", schema, user_input, next_step)

    async def async_step_finalize(self, _):
        """Finalize the creation. Should be overriden by underlyings"""
        if not self._infos[CONF_USE_WINDOW_FEATURE]:
            self._infos[CONF_USE_WINDOW_CENTRAL_CONFIG] = False
            if CONF_WINDOW_SENSOR in self._infos:
                del self._infos[CONF_WINDOW_SENSOR]
            if CONF_WINDOW_AUTO_CLOSE_THRESHOLD in self._infos:
                del self._infos[CONF_WINDOW_AUTO_CLOSE_THRESHOLD]
            if CONF_WINDOW_AUTO_OPEN_THRESHOLD in self._infos:
                del self._infos[CONF_WINDOW_AUTO_OPEN_THRESHOLD]
            if CONF_WINDOW_AUTO_MAX_DURATION in self._infos:
                del self._infos[CONF_WINDOW_AUTO_MAX_DURATION]
        if not self._infos[CONF_USE_MOTION_FEATURE]:
            self._infos[CONF_USE_MOTION_CENTRAL_CONFIG] = False
            if CONF_MOTION_SENSOR in self._infos:
                del self._infos[CONF_MOTION_SENSOR]
        if not self._infos[CONF_USE_POWER_FEATURE]:
            self._infos[CONF_USE_POWER_CENTRAL_CONFIG] = False
            if CONF_POWER_SENSOR in self._infos:
                del self._infos[CONF_POWER_SENSOR]
            if CONF_MAX_POWER_SENSOR in self._infos:
                del self._infos[CONF_MAX_POWER_SENSOR]
        if not self._infos[CONF_USE_PRESENCE_FEATURE]:
            self._infos[CONF_USE_PRESENCE_CENTRAL_CONFIG] = False
            if CONF_PRESENCE_SENSOR in self._infos:
                del self._infos[CONF_PRESENCE_SENSOR]
        if not self._infos[CONF_USE_CENTRAL_BOILER_FEATURE]:
            if CONF_CENTRAL_BOILER_ACTIVATION_SRV in self._infos:
                del self._infos[CONF_CENTRAL_BOILER_ACTIVATION_SRV]
            if CONF_CENTRAL_BOILER_DEACTIVATION_SRV in self._infos:
                del self._infos[CONF_CENTRAL_BOILER_DEACTIVATION_SRV]
        if not self._infos[CONF_USE_AUTO_START_STOP_FEATURE]:
            self._infos[CONF_AUTO_START_STOP_LEVEL] = AUTO_START_STOP_LEVEL_NONE

        # Never persist a ``control`` mode that was not explicitly confirmed.
        ho_section = self._infos.get(CONF_HEATING_ORCHESTRATION)
        if isinstance(ho_section, Mapping) and ho_section.get(CONF_HO_MODE) == HO_MODE_CONTROL and ho_section.get(CONF_HO_CONTROL_CONFIRMED) is not True:
            _LOGGER.warning("The boiler control mode was not confirmed: the boiler orchestration is saved in observe mode")
            self._infos[CONF_HEATING_ORCHESTRATION] = {**ho_section, CONF_HO_MODE: HO_MODE_OBSERVE}
            ho_section = self._infos[CONF_HEATING_ORCHESTRATION]

        # Same rule for the PDC: no stored ``control`` without the explicit confirmation, and
        # never in a release whose gate does not offer it.
        if isinstance(ho_section, Mapping) and ho_section.get(CONF_HO_PDC_MODE) == HO_MODE_CONTROL and (
            not self._pdc_allow_control or ho_section.get(CONF_HO_PDC_CONTROL_CONFIRMED) is not True
        ):
            _LOGGER.warning("The PDC control mode was not confirmed: the PDC orchestration is saved in observe mode")
            self._infos[CONF_HEATING_ORCHESTRATION] = {**ho_section, CONF_HO_PDC_MODE: HO_MODE_OBSERVE, CONF_HO_PDC_CONTROL_CONFIRMED: False}

        # Removes temporary value
        if COMES_FROM in self._infos:
            del self._infos[COMES_FROM]


class VersatileThermostatConfigFlow(  # pylint: disable=abstract-method
    VersatileThermostatBaseConfigFlow, HAConfigFlow, domain=DOMAIN
):
    """Handle a config flow for Versatile Thermostat."""

    def __init__(self) -> None:
        # self._info = dict()
        super().__init__(dict())
        _LOGGER.debug("CTOR ConfigFlow")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        """Get options flow for this handler"""
        # #713 doesn't work as explained here:https://developers.home-assistant.io/blog/2024/11/12/options-flow
        #  should be - return VersatileThermostatOptionsFlowHandler() but hass is not initialized
        return VersatileThermostatOptionsFlowHandler(config_entry)

    async def async_step_finalize(self, _):
        """Finalization of the ConfigEntry creation"""
        _LOGGER.debug("ConfigFlow.async_finalize")
        await super().async_step_finalize(_)

        return self.async_create_entry(title=self._infos[CONF_NAME], data=self._infos)


class VersatileThermostatOptionsFlowHandler(
    VersatileThermostatBaseConfigFlow, OptionsFlow
):
    """Handle options flow for Versatile Thermostat integration."""

    # The boiler ``control`` mode is offered only when its release gate allows it.
    _ho_allow_control = HO_BOILER_CONTROL_AVAILABLE
    # The PDC ``control`` mode has an independent release gate.
    _pdc_allow_control = HO_PDC_CONTROL_ENABLED

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""

        self._conf_app_id: str | None = None

        super().__init__(config_entry.data.copy())
        # #713
        # self.config_entry = config_entry
        _LOGGER.debug(
            "CTOR VersatileThermostatOptionsFlowHandler info: %s, entry_id: %s",
            self._infos,
            config_entry.entry_id,
        )

    async def async_step_init(self, user_input=None):
        """Manage basic options."""
        _LOGGER.debug(
            "Into OptionsFlowHandler.async_step_init user_input =%s",
            user_input,
        )

        self._placeholders = {
            CONF_NAME: self._infos[CONF_NAME],
            PLUGINS_LINK_PLACEHOLDER: PLUGINS_LINK,
        }

        return await self.async_step_menu(user_input)

    async def async_step_finalize(self, _):
        """Finalization of the ConfigEntry creation"""

        _LOGGER.info(
            "Recreating entry %s due to configuration change. New config is now: %s",
            self.config_entry.entry_id,
            self._infos,
        )
        await super().async_step_finalize(_)

        old_section = self.config_entry.data.get(CONF_HEATING_ORCHESTRATION)
        if old_section != self._infos.get(CONF_HEATING_ORCHESTRATION):
            from .vtherm_central_api import VersatileThermostatAPI

            api = VersatileThermostatAPI.get_vtherm_api(self.hass)
            pdc = api.heating_pdc_manager if api else None
            boiler = api.heating_orchestration_manager if api else None
            if (
                pdc is not None and pdc.runtime is not None and pdc.runtime.has_active_sessions
                or boiler is not None and boiler.room_manager is not None and boiler.room_manager.has_override
            ):
                return self.async_abort(reason="heating_session_active")
        self.hass.config_entries.async_update_entry(self.config_entry, data=self._infos)
        return self.async_create_entry(title=None, data=None)
