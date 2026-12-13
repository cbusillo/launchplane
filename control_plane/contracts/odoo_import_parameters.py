"""Non-secret import settings whose values are owned by the lane runtime records."""

ODOO_TESTING_IMPORT_PARAMETER_KEYS = frozenset(
    {"cm_data.db.user", "repairshopr.sync_db.user", "repairshopr.sync_db.host"}
)
ODOO_PRELAUNCH_PRODUCTION_PARAMETER_KEYS = frozenset({"cm_data.db.host"})
ODOO_IMPORT_PARAMETER_KEYS = (
    ODOO_TESTING_IMPORT_PARAMETER_KEYS | ODOO_PRELAUNCH_PRODUCTION_PARAMETER_KEYS
)


def import_parameter_runtime_key(key: str) -> str:
    if key not in ODOO_IMPORT_PARAMETER_KEYS:
        raise ValueError("Unsupported non-secret Odoo import parameter.")
    return config_parameter_runtime_key(key)


def config_parameter_runtime_key(key: str) -> str:
    """Encode a config parameter name using the runtime transport convention."""
    return "ENV_OVERRIDE_CONFIG_PARAM__" + key.upper().replace(".", "__")
