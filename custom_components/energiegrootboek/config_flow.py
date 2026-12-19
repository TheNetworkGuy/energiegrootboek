"""Config flow: pick the meters and price sensors in the UI."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_CONSUMERS,
    CONF_DEADBAND_W,
    CONF_EXPORT_FACTOR,
    CONF_EXPORT_FEE,
    CONF_GAP_SECONDS,
    CONF_GRID_EXPORT,
    CONF_GRID_IMPORT,
    CONF_GRID_INVERT,
    CONF_GRID_MODE,
    CONF_GRID_NET,
    CONF_GRID_POWER,
    CONF_PRICE_ATTRIBUTE,
    CONF_PRICE_EXPORT,
    CONF_PRICE_IMPORT,
    CONF_REFERENCE_EUR,
    CONF_REFERENCE_KWH,
    CONF_REFERENCE_TAX,
    CONF_SOLAR,
    CONF_SOLAR_POWER,
    CONF_EXTRA_SOLAR,
    DEFAULT_DEADBAND_W,
    DEFAULT_EXPORT_FACTOR,
    DEFAULT_EXPORT_FEE,
    DEFAULT_GAP_SECONDS,
    DEFAULT_PRICE_ATTRIBUTE,
    DOMAIN,
)
from .core.channels import GRID_NET, GRID_SIGNED, GRID_TWO, build_specs, slugify

SENSOR_OR_NUMBER = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["sensor", "input_number"]))
SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))


def _validate(hass, config: dict[str, Any]) -> str | None:
    def unit_of(entity_id: str) -> str | None:
        state = hass.states.get(entity_id)
        return state.attributes.get("unit_of_measurement") if state else None

    try:
        build_specs(config, unit_of)
    except ValueError:
        return "invalid_meter"
    return None


class EnergiegrootboekConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {CONF_CONSUMERS: []}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            self._data[CONF_GRID_MODE] = user_input[CONF_GRID_MODE]
            return await self.async_step_grid()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required(CONF_GRID_MODE, default=GRID_TWO): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[GRID_TWO, GRID_NET, GRID_SIGNED],
                        translation_key="grid_mode",
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }),
        )

    async def async_step_grid(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        mode = self._data[CONF_GRID_MODE]
        errors: dict[str, str] = {}
        if user_input is not None:
            candidate = {**self._data, **user_input}
            if (err := _validate(self.hass, candidate)) is None:
                self._data = candidate
                return await self.async_step_sources()
            errors["base"] = err
        if mode == GRID_TWO:
            schema = {
                vol.Required(CONF_GRID_IMPORT): SENSOR,
                vol.Optional(CONF_GRID_EXPORT): SENSOR,
            }
        elif mode == GRID_NET:
            schema = {vol.Required(CONF_GRID_NET): SENSOR,
                      vol.Optional(CONF_GRID_INVERT, default=False): bool}
        else:
            schema = {vol.Required(CONF_GRID_POWER): SENSOR,
                      vol.Optional(CONF_GRID_INVERT, default=False): bool}
        return self.async_show_form(step_id="grid", data_schema=vol.Schema(schema), errors=errors)

    async def async_step_sources(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            candidate = {**self._data, **user_input}
            if (err := _validate(self.hass, candidate)) is None:
                self._data = candidate
                return await self.async_step_consumer()
            errors["base"] = err
        return self.async_show_form(
            step_id="sources",
            data_schema=vol.Schema({
                vol.Optional(CONF_SOLAR): SENSOR,
                vol.Optional(CONF_SOLAR_POWER): SENSOR,
                vol.Required(CONF_PRICE_IMPORT): SENSOR,
                vol.Optional(CONF_PRICE_EXPORT): SENSOR,
                vol.Optional(CONF_PRICE_ATTRIBUTE, default=DEFAULT_PRICE_ATTRIBUTE): str,
            }),
            errors=errors,
        )

    async def async_step_consumer(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            name = (user_input.get("name") or "").strip()
            entity_id = user_input.get("entity_id")
            if name and entity_id:
                consumers = [*self._data[CONF_CONSUMERS], {"name": name, "entity_id": entity_id}]
                candidate = {**self._data, CONF_CONSUMERS: consumers}
                if (err := _validate(self.hass, candidate)) is None:
                    self._data = candidate
                    if user_input.get("add_another"):
                        return await self.async_step_consumer()
                    return self._create()
                errors["base"] = err
            elif name or entity_id:
                errors["base"] = "consumer_incomplete"
            else:
                return self._create()
        return self.async_show_form(
            step_id="consumer",
            data_schema=vol.Schema({
                vol.Optional("name"): str,
                vol.Optional("entity_id"): SENSOR,
                vol.Optional("add_another", default=False): bool,
            }),
            errors=errors,
        )

    def _create(self) -> ConfigFlowResult:
        return self.async_create_entry(title="Energiegrootboek", data=self._data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EnergiegrootboekOptionsFlow()


class EnergiegrootboekOptionsFlow(OptionsFlow):
    """Settings, solar installations and consumers, each in its own step."""

    def _current(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    def _save(self, changes: dict[str, Any]) -> ConfigFlowResult | str:
        """Validate the merged config; store it or return an error key."""
        options = {**self.config_entry.options, **changes}
        if (err := _validate(self.hass, {**self.config_entry.data, **options})) is not None:
            return err
        return self.async_create_entry(data=options)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["settings", "solar", "consumers", "validation"])

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            result = self._save({
                CONF_GAP_SECONDS: user_input[CONF_GAP_SECONDS],
                CONF_DEADBAND_W: user_input[CONF_DEADBAND_W],
                CONF_EXPORT_FEE: user_input[CONF_EXPORT_FEE],
                CONF_EXPORT_FACTOR: user_input[CONF_EXPORT_FACTOR],
            })
            if not isinstance(result, str):
                return result
            errors["base"] = result
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema({
                vol.Required(CONF_GAP_SECONDS,
                             default=current.get(CONF_GAP_SECONDS, DEFAULT_GAP_SECONDS)):
                    vol.All(vol.Coerce(int), vol.Range(min=60, max=3600)),
                vol.Required(CONF_DEADBAND_W,
                             default=current.get(CONF_DEADBAND_W, DEFAULT_DEADBAND_W)):
                    vol.All(vol.Coerce(float), vol.Range(min=0, max=500)),
                vol.Required(CONF_EXPORT_FEE,
                             default=current.get(CONF_EXPORT_FEE, DEFAULT_EXPORT_FEE)):
                    vol.All(vol.Coerce(float), vol.Range(min=-1, max=1)),
                vol.Required(CONF_EXPORT_FACTOR,
                             default=current.get(CONF_EXPORT_FACTOR, DEFAULT_EXPORT_FACTOR)):
                    vol.All(vol.Coerce(float), vol.Range(min=0, max=2)),
            }),
            errors=errors,
        )

    async def async_step_validation(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = self._current()
        errors: dict[str, str] = {}
        fields = {CONF_REFERENCE_KWH: SENSOR, CONF_REFERENCE_EUR: SENSOR,
                  CONF_REFERENCE_TAX: SENSOR_OR_NUMBER}
        if user_input is not None:
            values = {k: user_input.get(k) for k in fields}
            if any(values.values()) and not values[CONF_REFERENCE_KWH]:
                errors["base"] = "validation_incomplete"
            else:
                result = self._save(values)
                if not isinstance(result, str):
                    return result
                errors["base"] = result
        return self.async_show_form(
            step_id="validation",
            data_schema=vol.Schema({
                vol.Optional(k, description={"suggested_value": current.get(k)}): sel
                for k, sel in fields.items()
            }),
            errors=errors,
        )

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = self._current()
        extra: list[dict[str, str]] = list(current.get(CONF_EXTRA_SOLAR, []))
        errors: dict[str, str] = {}
        if user_input is not None:
            remove = set(user_input.get("remove", []))
            kept = [i for i in extra if slugify(i["name"]) not in remove]
            name = (user_input.get("name") or "").strip()
            entity_id = user_input.get("entity_id")
            if name and entity_id:
                inst = {"name": name, "entity_id": entity_id}
                if user_input.get("power_entity_id"):
                    inst["power_entity_id"] = user_input["power_entity_id"]
                kept.append(inst)
            elif name or entity_id or user_input.get("power_entity_id"):
                errors["base"] = "solar_incomplete"
            if not errors:
                result = self._save({
                    CONF_SOLAR: user_input.get(CONF_SOLAR),
                    CONF_SOLAR_POWER: user_input.get(CONF_SOLAR_POWER),
                    CONF_EXTRA_SOLAR: kept,
                })
                if not isinstance(result, str):
                    return result
                errors["base"] = result
        return self.async_show_form(
            step_id="solar",
            data_schema=vol.Schema({
                vol.Optional(CONF_SOLAR, description={"suggested_value": current.get(CONF_SOLAR)}):
                    SENSOR,
                vol.Optional(CONF_SOLAR_POWER,
                             description={"suggested_value": current.get(CONF_SOLAR_POWER)}): SENSOR,
                vol.Optional("remove", default=[]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[{"value": slugify(i["name"]), "label": i["name"]} for i in extra],
                        multiple=True,
                    )
                ),
                vol.Optional("name"): str,
                vol.Optional("entity_id"): SENSOR,
                vol.Optional("power_entity_id"): SENSOR,
            }),
            errors=errors,
        )

    async def async_step_consumers(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = self._current()
        consumers: list[dict[str, str]] = list(current.get(CONF_CONSUMERS, []))
        errors: dict[str, str] = {}
        if user_input is not None:
            remove = set(user_input.get("remove", []))
            kept = [c for c in consumers if slugify(c["name"]) not in remove]
            name = (user_input.get("name") or "").strip()
            entity_id = user_input.get("entity_id")
            if name and entity_id:
                kept.append({"name": name, "entity_id": entity_id})
            elif name or entity_id:
                errors["base"] = "consumer_incomplete"
            if not errors:
                result = self._save({CONF_CONSUMERS: kept})
                if not isinstance(result, str):
                    return result
                errors["base"] = result
        return self.async_show_form(
            step_id="consumers",
            data_schema=vol.Schema({
                vol.Optional("remove", default=[]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[{"value": slugify(c["name"]), "label": c["name"]} for c in consumers],
                        multiple=True,
                    )
                ),
                vol.Optional("name"): str,
                vol.Optional("entity_id"): SENSOR,
            }),
            errors=errors,
        )
