"""Constants for the Device Costs integration."""

DOMAIN = "device_costs"

CONF_PRICE_ENTITY = "price_entity"
CONF_SOURCE_ENTITY = "source_entity"
CONF_POWER_ENTITY = "power_entity"
CONF_EXCLUDE = "exclude_entities"
SUBENTRY_DEVICE = "device"

# Integrations with a get_rates action, which knows past prices exactly.
RATE_PROVIDERS = {"edf_kraken"}
SERVICE_GET_RATES = "get_rates"

# Charging sessions, an optional section of a device.
CONF_SESSIONS = "sessions"
CONF_TRACK = "track"
CONF_MIN_POWER = "min_power"  # kW
CONF_START_AFTER = "start_after"  # minutes
CONF_END_AFTER = "end_after"  # minutes
SESSION_DEFAULTS = {CONF_MIN_POWER: 1.0, CONF_START_AFTER: 2, CONF_END_AFTER: 15}

BUSINESS = "business"
PERSONAL = "personal"
