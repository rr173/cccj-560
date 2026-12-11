"""Django settings for the calibration service test/demo project.

Station routing is configured through environment variables so the same
project can drive the two-PostgreSQL acceptance environment:

``CALIBRATION_EAST_DB`` / ``CALIBRATION_WEST_DB`` select the database aliases
used for the east and west stations, and ``CALIBRATION_CONTROL_DB`` selects
the alias for routing state.  The default (SQLite) layout is enough to run
the unit tests.
"""

import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _postgres(alias, host_env, name_env, default_name):
    return {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": os.environ.get(host_env, ""),
        "PORT": os.environ.get(host_env.replace("HOST", "PORT"), "5432"),
        "NAME": os.environ.get(name_env, default_name),
        "USER": os.environ.get("CALIBRATION_DB_USER", "postgres"),
        "PASSWORD": os.environ.get("CALIBRATION_DB_PASSWORD", ""),
        "CONN_MAX_AGE": 0,
        "OPTIONS": {"connect_timeout": 5} if os.environ.get(host_env) else {},
    }


DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(BASE_DIR, "calibration.sqlite3"),
    },
    "east": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(BASE_DIR, "east.sqlite3"),
    },
    "west": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(BASE_DIR, "west.sqlite3"),
    },
}

if os.environ.get("CALIBRATION_USE_POSTGRES"):
    DATABASES["east"] = _postgres(
        "east", "CALIBRATION_EAST_HOST", "CALIBRATION_EAST_NAME", "calibration_east"
    )
    DATABASES["west"] = _postgres(
        "west", "CALIBRATION_WEST_HOST", "CALIBRATION_WEST_NAME", "calibration_west"
    )
    if os.environ.get("CALIBRATION_CONTROL_HOST"):
        DATABASES["default"] = _postgres(
            "default",
            "CALIBRATION_CONTROL_HOST",
            "CALIBRATION_CONTROL_NAME",
            "calibration_control",
        )

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "reversion",
    "calibration",
]

MIDDLEWARE = []

ROOT_URLCONF = "demo_project.urls"

SECRET_KEY = "calibration-service-test-key"
DEBUG = False
ALLOWED_HOSTS = ["*"]
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# Station -> database alias.  Persisted StationRoute rows (written by the
# handover) take precedence over this mapping.
CALIBRATION_STATIONS = {
    "east": os.environ.get("CALIBRATION_EAST_DB", "east"),
    "west": os.environ.get("CALIBRATION_WEST_DB", "west"),
}
CALIBRATION_CONTROL_DB = os.environ.get("CALIBRATION_CONTROL_DB", "default")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
}
