"""Constants for Energiegrootboek."""

DOMAIN = "energiegrootboek"
DB_FILENAME = "energiegrootboek.db"

CONF_GRID_MODE = "grid_mode"
CONF_GRID_IMPORT = "grid_import"
CONF_GRID_EXPORT = "grid_export"
CONF_GRID_NET = "grid_net"
CONF_GRID_POWER = "grid_power"
CONF_GRID_INVERT = "grid_invert"
CONF_SOLAR = "solar"
CONF_SOLAR_POWER = "solar_power"
CONF_EXTRA_SOLAR = "extra_solar"  # [{name, entity_id, power_entity_id?}]
CONF_PRICE_IMPORT = "price_import"
CONF_PRICE_EXPORT = "price_export"
CONF_PRICE_ATTRIBUTE = "price_attribute"
CONF_CONSUMERS = "consumers"
CONF_SAMPLE_SECONDS = "sample_seconds"
CONF_GAP_SECONDS = "gap_seconds"
CONF_DEADBAND_W = "deadband_w"

DEFAULT_PRICE_ATTRIBUTE = "prices"
DEFAULT_SAMPLE_SECONDS = 60
DEFAULT_GAP_SECONDS = 300
DEFAULT_DEADBAND_W = 0.0

PRICE_CAPTURE_MINUTES = 15

# validation against the supplier's figures for yesterday (all optional)
CONF_REFERENCE_KWH = "reference_kwh"
CONF_REFERENCE_EUR = "reference_eur"
CONF_REFERENCE_TAX = "reference_tax"

CONF_EXPORT_FEE = "export_fee"
CONF_EXPORT_FACTOR = "export_factor"
DEFAULT_EXPORT_FEE = 0.0
DEFAULT_EXPORT_FACTOR = 1.0
