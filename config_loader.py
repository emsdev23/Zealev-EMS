"""Central loader for all connection settings.

All IP addresses, hosts, ports, usernames and passwords live in
``config/settings.json``. Every script imports :func:`load_config` from here
instead of hardcoding values.

The config path can be overridden with the ``ZEALEV_CONFIG`` environment
variable. Individual values can still be overridden with environment
variables (see ``_ENV_OVERRIDES`` below) so existing deployments keep working.
"""

import json
import os

_ROOT = os.path.dirname(os.path.abspath(__file__))


def _candidate_paths():
    """Config locations, in priority order (excluding ZEALEV_CONFIG)."""
    cwd = os.getcwd()
    return [
        os.path.join(_ROOT, "config", "settings.json"),
        os.path.join(os.path.dirname(_ROOT), "config", "settings.json"),
        os.path.join(cwd, "config", "settings.json"),
        os.path.join(os.path.dirname(cwd), "config", "settings.json"),
    ]

# (section, key, env var name, cast)
_ENV_OVERRIDES = [
    ("emsDB", "host", "EMS_DB_HOST", str),
    ("emsDB", "port", "EMS_DB_PORT", int),
    ("emsDB", "user", "EMS_DB_USER", str),
    ("emsDB", "password", "EMS_DB_PASSWORD", str),
    ("emsDB", "database", "EMS_DB_NAME", str),
    ("awsDB", "host", "AWS_DB_HOST", str),
    ("awsDB", "port", "AWS_DB_PORT", int),
    ("awsDB", "user", "AWS_DB_USER", str),
    ("awsDB", "password", "AWS_DB_PASSWORD", str),
    ("awsDB", "database", "AWS_DB_NAME", str),
    ("zealevDB", "host", "ZEALEV_DB_HOST", str),
    ("zealevDB", "port", "ZEALEV_DB_PORT", int),
    ("zealevDB", "user", "ZEALEV_DB_USER", str),
    ("zealevDB", "password", "ZEALEV_DB_PASSWORD", str),
    ("zealevDB", "database", "ZEALEV_DB_NAME", str),
    ("bmsDB", "host", "BMS_DB_HOST", str),
    ("bmsDB", "port", "BMS_DB_PORT", int),
    ("bmsDB", "user", "BMS_DB_USER", str),
    ("bmsDB", "password", "BMS_DB_PASSWORD", str),
    ("bmsDB", "database", "BMS_DB_NAME", str),
    ("ioe", "host", "BMS_SERVER_IP", str),
    ("ioe", "port", "BMS_SERVER_PORT", int),
    ("ioe", "bat_host", "BMS_BAT_SERVER_IP", str),
    ("ioe", "bat_port", "BMS_BAT_SERVER_PORT", int),
    ("ioe", "afehost", "BMS_CONV_SERVER_IP", str),
    ("ioe", "afeport", "BMS_CONV_SERVER_PORT", int),
    ("ioe", "reply_host", "BMS_REPLY_HOST", str),
    ("ioe", "reply_port", "BMS_REPLY_PORT", int),
    ("ioe", "control_host", "BMS_CONTROL_HOST", str),
    ("ioe", "control_port", "BMS_CONTROL_PORT", int),
    ("auth", "username", "IOE_AUTH_USER", str),
    ("auth", "password", "IOE_AUTH_PASS", str),
]


def config_path():
    override = os.environ.get("ZEALEV_CONFIG")
    if override:
        return override
    candidates = _candidate_paths()
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise FileNotFoundError(
        "config/settings.json not found. Searched:\n  " + "\n  ".join(candidates)
    )


def load_config():
    """Load the JSON config and apply environment overrides."""
    path = config_path()
    with open(path, "r") as f:
        cfg = json.load(f)

    for section, key, env_name, cast in _ENV_OVERRIDES:
        value = os.environ.get(env_name)
        if value is not None and value != "":
            cfg.setdefault(section, {})[key] = cast(value)

    return cfg


def get_ioe():
    return load_config().get("ioe", {})


def get_db(section="emsDB"):
    return load_config().get(section, {})


def get_auth():
    return load_config().get("auth", {})


def get_server(name):
    return load_config().get("servers", {}).get(name, {})
