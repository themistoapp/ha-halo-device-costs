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
