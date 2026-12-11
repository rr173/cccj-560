# Generated for the review (re-check) workflow and its routable database.
#
# The review data plane is independent of the station calibration databases:
# ``ReviewRoute`` is control-plane state (CALIBRATION_CONTROL_DB) while the
# work tables (``ReviewConfig`` / ``ReviewItem`` / ``ReviewOutcome``) belong
# only in the review databases (CALIBRATION_REVIEW_DEFAULT_DB /
# CALIBRATION_REVIEW_STATIONS).  A plain ``migrate`` must therefore create
# only the tables each database role needs.
#
# Django cannot express per-database operation filtering through its normal
# migration ``operations`` (the project state always describes every model),
# so the model *state* operations run with ``SeparateDatabaseAndState`` while
# the actual schema is created by scoped ``RunSQL`` blocks.  ``makemigrations
# --check`` stays consistent because the state operations describe the full
# model set; nothing is marked as unmanaged.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def _review_aliases():
    """Every configured database alias that may hold review work tables."""
    aliases = set()
    mapping = getattr(settings, "CALIBRATION_REVIEW_STATIONS", {}) or {}
    aliases.update(mapping.values())
    default = getattr(settings, "CALIBRATION_REVIEW_DEFAULT_DB", "")
    if default:
        aliases.add(default)
    for alias in getattr(settings, "DATABASES", {}):
        if alias.startswith("review"):
            aliases.add(alias)
    return aliases


REVIEW_ROUTE = migrations.CreateModel(
    name="ReviewRoute",
    fields=[
        ("station", models.CharField(max_length=64, primary_key=True, serialize=False)),
        ("db_alias", models.CharField(max_length=64)),
        ("source_alias", models.CharField(blank=True, default="", max_length=64)),
        ("state", models.CharField(db_index=True, default="normal", max_length=32)),
        ("safe_to_shutdown", models.BooleanField(default=False)),
        ("started_at", models.DateTimeField(blank=True, null=True)),
        ("cutover_at", models.DateTimeField(blank=True, null=True)),
        ("safe_to_shutdown_at", models.DateTimeField(blank=True, null=True)),
        ("updated_at", models.DateTimeField(auto_now=True)),
    ],
    options={"abstract": False},
)

REVIEW_CONFIG = migrations.CreateModel(
    name="ReviewConfig",
    fields=[
        ("station", models.CharField(max_length=64, primary_key=True, serialize=False)),
        ("start_after", models.BigIntegerField(default=0)),
        ("enabled_at", models.DateTimeField(auto_now_add=True)),
        ("updated_at", models.DateTimeField(auto_now=True)),
    ],
    options={"abstract": False},
)

REVIEW_ITEM = migrations.CreateModel(
    name="ReviewItem",
    fields=[
        ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
        ("station", models.CharField(db_index=True, max_length=64)),
        ("number", models.BigIntegerField()),
        (
            "state",
            models.CharField(
                choices=[("pending", "pending"), ("claimed", "claimed"), ("closed", "closed")],
                db_index=True,
                default="pending",
                max_length=16,
            ),
        ),
        ("comment", models.TextField(blank=True, default="")),
        ("snapshot", models.JSONField(default=dict)),
        ("token", models.CharField(blank=True, db_index=True, default="", max_length=64)),
        ("claimed_at", models.DateTimeField(blank=True, null=True)),
        ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
    ],
    options={"ordering": ("station", "number")},
)

REVIEW_OUTCOME = migrations.CreateModel(
    name="ReviewOutcome",
    fields=[
        ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
        ("station", models.CharField(db_index=True, max_length=64)),
        ("number", models.BigIntegerField()),
        (
            "verdict",
            models.CharField(
                choices=[("approved", "approved"), ("returned", "returned")],
                max_length=16,
            ),
        ),
        ("remark", models.TextField(blank=True, default="")),
        ("token", models.CharField(db_index=True, max_length=64)),
        ("closed_at", models.DateTimeField(db_index=True)),
        (
            "item",
            models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="outcomes",
                to="calibration.reviewitem",
            ),
        ),
    ],
    options={"ordering": ("station", "number")},
)

REVIEW_DATA_STATE_OPERATIONS = [
    REVIEW_CONFIG,
    REVIEW_ITEM,
    REVIEW_OUTCOME,
    migrations.AddConstraint(
        model_name="reviewitem",
        constraint=models.UniqueConstraint(
            fields=("station", "number"),
            name="calibration_reviewitem_station_number_uniq",
        ),
    ),
    migrations.AddIndex(
        model_name="reviewitem",
        index=models.Index(fields=("station", "state"), name="cal_review_st_state"),
    ),
    migrations.AddConstraint(
        model_name="reviewoutcome",
        constraint=models.UniqueConstraint(
            fields=("station", "number"),
            name="calibration_reviewoutcome_station_number_uniq",
        ),
    ),
]


# ---------------------------------------------------------------------------
# Scoped schema SQL.  PostgreSQL is the deployment target for the review
# databases; SQLite is used by the unit-test settings (where no review routing
# is configured and every table is created locally).
# ---------------------------------------------------------------------------

_CREATE_REVIEW_ROUTE = """
CREATE TABLE calibration_reviewroute (
    station varchar(64) NOT NULL PRIMARY KEY,
    db_alias varchar(64) NOT NULL,
    source_alias varchar(64) NOT NULL DEFAULT '',
    state varchar(32) NOT NULL DEFAULT 'normal',
    safe_to_shutdown boolean NOT NULL DEFAULT false,
    started_at timestamp with time zone NULL,
    cutover_at timestamp with time zone NULL,
    safe_to_shutdown_at timestamp with time zone NULL,
    updated_at timestamp with time zone NOT NULL
);
CREATE INDEX calibration_reviewroute_state_idx
    ON calibration_reviewroute (state);
"""

_DROP_REVIEW_ROUTE = "DROP TABLE IF EXISTS calibration_reviewroute CASCADE;"

_CREATE_REVIEW_DATA = """
CREATE TABLE calibration_reviewconfig (
    station varchar(64) NOT NULL PRIMARY KEY,
    start_after bigint NOT NULL,
    enabled_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL
);

CREATE TABLE calibration_reviewitem (
    id serial NOT NULL PRIMARY KEY,
    station varchar(64) NOT NULL,
    number bigint NOT NULL,
    state varchar(16) NOT NULL DEFAULT 'pending',
    comment text NOT NULL DEFAULT '',
    snapshot jsonb NOT NULL DEFAULT '{}',
    token varchar(64) NOT NULL DEFAULT '',
    claimed_at timestamp with time zone NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT calibration_reviewitem_station_number_uniq
        UNIQUE (station, number)
);
CREATE INDEX calibration_reviewitem_station_idx
    ON calibration_reviewitem (station);
CREATE INDEX calibration_reviewitem_state_idx
    ON calibration_reviewitem (state);
CREATE INDEX calibration_reviewitem_token_idx
    ON calibration_reviewitem (token);
CREATE INDEX calibration_reviewitem_created_at_idx
    ON calibration_reviewitem (created_at);
CREATE INDEX cal_review_st_state
    ON calibration_reviewitem (station, state);

CREATE TABLE calibration_reviewoutcome (
    id serial NOT NULL PRIMARY KEY,
    station varchar(64) NOT NULL,
    number bigint NOT NULL,
    verdict varchar(16) NOT NULL,
    remark text NOT NULL DEFAULT '',
    token varchar(64) NOT NULL,
    closed_at timestamp with time zone NOT NULL,
    item_id integer NOT NULL
        REFERENCES calibration_reviewitem (id) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT calibration_reviewoutcome_station_number_uniq
        UNIQUE (station, number)
);
CREATE INDEX calibration_reviewoutcome_station_idx
    ON calibration_reviewoutcome (station);
CREATE INDEX calibration_reviewoutcome_token_idx
    ON calibration_reviewoutcome (token);
CREATE INDEX calibration_reviewoutcome_closed_at_idx
    ON calibration_reviewoutcome (closed_at);
"""

_DROP_REVIEW_DATA = """
DROP TABLE IF EXISTS calibration_reviewoutcome CASCADE;
DROP TABLE IF EXISTS calibration_reviewitem CASCADE;
DROP TABLE IF EXISTS calibration_reviewconfig CASCADE;
"""

_CREATE_REVIEW_DATA_SQLITE = """
CREATE TABLE calibration_reviewconfig (
    station varchar(64) NOT NULL PRIMARY KEY,
    start_after bigint NOT NULL,
    enabled_at datetime NOT NULL,
    updated_at datetime NOT NULL
);

CREATE TABLE calibration_reviewitem (
    id integer NOT NULL PRIMARY KEY AUTOINCREMENT,
    station varchar(64) NOT NULL,
    number bigint NOT NULL,
    state varchar(16) NOT NULL DEFAULT 'pending',
    comment text NOT NULL DEFAULT '',
    snapshot json NOT NULL DEFAULT '{}',
    token varchar(64) NOT NULL DEFAULT '',
    claimed_at datetime NULL,
    created_at datetime NOT NULL,
    CONSTRAINT calibration_reviewitem_station_number_uniq
        UNIQUE (station, number)
);
CREATE INDEX calibration_reviewitem_station_idx
    ON calibration_reviewitem (station);
CREATE INDEX calibration_reviewitem_state_idx
    ON calibration_reviewitem (state);
CREATE INDEX calibration_reviewitem_token_idx
    ON calibration_reviewitem (token);
CREATE INDEX calibration_reviewitem_created_at_idx
    ON calibration_reviewitem (created_at);
CREATE INDEX cal_review_st_state
    ON calibration_reviewitem (station, state);

CREATE TABLE calibration_reviewoutcome (
    id integer NOT NULL PRIMARY KEY AUTOINCREMENT,
    station varchar(64) NOT NULL,
    number bigint NOT NULL,
    verdict varchar(16) NOT NULL,
    remark text NOT NULL DEFAULT '',
    token varchar(64) NOT NULL,
    closed_at datetime NOT NULL,
    item_id integer NOT NULL REFERENCES calibration_reviewitem (id) DEFERRABLE INITIALLY DEFERRED,
    CONSTRAINT calibration_reviewoutcome_station_number_uniq
        UNIQUE (station, number)
);
CREATE INDEX calibration_reviewoutcome_station_idx
    ON calibration_reviewoutcome (station);
CREATE INDEX calibration_reviewoutcome_token_idx
    ON calibration_reviewoutcome (token);
CREATE INDEX calibration_reviewoutcome_closed_at_idx
    ON calibration_reviewoutcome (closed_at);
"""

_CREATE_REVIEW_ROUTE_SQLITE = """
CREATE TABLE calibration_reviewroute (
    station varchar(64) NOT NULL PRIMARY KEY,
    db_alias varchar(64) NOT NULL,
    source_alias varchar(64) NOT NULL DEFAULT '',
    state varchar(32) NOT NULL DEFAULT 'normal',
    safe_to_shutdown bool NOT NULL DEFAULT 0,
    started_at datetime NULL,
    cutover_at datetime NULL,
    safe_to_shutdown_at datetime NULL,
    updated_at datetime NOT NULL
);
CREATE INDEX calibration_reviewroute_state_idx
    ON calibration_reviewroute (state);
"""


def apply_scoped_schema(apps, schema_editor):
    """Create the schema tables this database's role is responsible for."""
    alias = schema_editor.connection.alias
    control_alias = getattr(settings, "CALIBRATION_CONTROL_DB", "default")
    review_aliases = _review_aliases()
    if schema_editor.connection.vendor == "sqlite":
        route_sql, data_sql = _CREATE_REVIEW_ROUTE_SQLITE, _CREATE_REVIEW_DATA_SQLITE
    else:
        route_sql, data_sql = _CREATE_REVIEW_ROUTE, _CREATE_REVIEW_DATA
    existing = set(schema_editor.connection.introspection.table_names())

    def run(script):
        for statement in schema_editor.connection.ops.prepare_sql_script(script):
            schema_editor.execute(statement, params=None)

    if not review_aliases:
        # Plain SQLite/unit settings without review routing: create all.
        if "calibration_reviewroute" not in existing:
            run(route_sql)
        if "calibration_reviewitem" not in existing:
            run(data_sql)
        return
    if alias == control_alias and "calibration_reviewroute" not in existing:
        run(route_sql)
    if alias in review_aliases and "calibration_reviewitem" not in existing:
        run(data_sql)


def drop_scoped_schema(apps, schema_editor):
    """Drop the tables this database role owns."""
    alias = schema_editor.connection.alias
    control_alias = getattr(settings, "CALIBRATION_CONTROL_DB", "default")
    review_aliases = _review_aliases()

    def run(script):
        for statement in schema_editor.connection.ops.prepare_sql_script(script):
            schema_editor.execute(statement, params=None)

    if not review_aliases:
        run(_DROP_REVIEW_DATA)
        run(_DROP_REVIEW_ROUTE)
        return
    if alias in review_aliases:
        run(_DROP_REVIEW_DATA)
    if alias == control_alias:
        run(_DROP_REVIEW_ROUTE)


class Migration(migrations.Migration):

    dependencies = [
        ("calibration", "0002_instruments"),
    ]

    # The state operations describe every review model so the autodetector
    # sees no drift; the SeparateDatabaseAndState wrapper means they create no
    # schema themselves.  The scoped RunPython creates the real tables.
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[REVIEW_ROUTE, *REVIEW_DATA_STATE_OPERATIONS],
            database_operations=[
                migrations.RunPython(
                    code=apply_scoped_schema,
                    reverse_code=drop_scoped_schema,
                )
            ],
        )
    ]
