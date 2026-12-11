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
    # Review (re-check) databases.  The quality team's data plane is
    # independent of the two station calibration databases and can be replaced
    # online by a review handover.
    "review_old": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(BASE_DIR, "review_old.sqlite3"),
    },
    "review_new": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.path.join(BASE_DIR, "review_new.sqlite3"),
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
    DATABASES["review_old"] = _postgres(
        "review_old",
        "CALIBRATION_REVIEW_OLD_HOST",
        "CALIBRATION_REVIEW_OLD_NAME",
        "review_old",
    )
    DATABASES["review_new"] = _postgres(
        "review_new",
        "CALIBRATION_REVIEW_NEW_HOST",
        "CALIBRATION_REVIEW_NEW_NAME",
        "review_new",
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

# Review workflow routing.  Stations are enabled at runtime (the enable call
# records a ReviewConfig and a persisted ReviewRoute); the default alias below
# says which review database a freshly enabled station starts on.
CALIBRATION_REVIEW_DEFAULT_DB = os.environ.get(
    "CALIBRATION_REVIEW_DEFAULT_DB", "review_old"
)
CALIBRATION_REVIEW_STATIONS = {}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
}
