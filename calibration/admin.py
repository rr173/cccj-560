"""Django admin for physical instruments and their attribution history.

The JSON HTTP API and the ``calibration_instrument`` management command are
the primary operational interfaces; this admin registration gives
administrators a browsable view when the host project enables
``django.contrib.admin``.
"""

from django.contrib import admin

from calibration.models import (
    Device,
    Instrument,
    InstrumentEvent,
    InstrumentMove,
    ReviewConfig,
    ReviewItem,
    ReviewOutcome,
    ReviewRoute,
)


@admin.register(Instrument)
class InstrumentAdmin(admin.ModelAdmin):
    list_display = ("serial", "station", "number", "label", "updated_at")
    list_filter = ("station",)
    search_fields = ("serial", "label")
    fields = ("serial", "station", "number", "label")


@admin.register(InstrumentMove)
class InstrumentMoveAdmin(admin.ModelAdmin):
    list_display = (
        "serial",
        "kind",
        "from_station",
        "from_number",
        "to_station",
        "to_number",
        "created_at",
    )
    list_filter = ("kind", "to_station")
    search_fields = ("serial",)
    readonly_fields = (
        "instrument",
        "serial",
        "kind",
        "from_station",
        "from_number",
        "to_station",
        "to_number",
        "comment",
        "created_at",
    )


@admin.register(InstrumentEvent)
class InstrumentEventAdmin(admin.ModelAdmin):
    list_display = (
        "serial",
        "station",
        "device_number",
        "revision_number",
        "value",
        "created_at",
    )
    list_filter = ("station", "serial")
    search_fields = ("serial", "comment")
    readonly_fields = (
        "serial",
        "station",
        "device_number",
        "revision_number",
        "value",
        "comment",
        "created_at",
        "station_revision",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = ("station", "number", "serial", "value", "current_revision")
    list_filter = ("station",)
    search_fields = ("serial", "key")


@admin.register(ReviewRoute)
class ReviewRouteAdmin(admin.ModelAdmin):
    list_display = ("station", "db_alias", "state", "safe_to_shutdown", "updated_at")
    list_filter = ("state",)
    search_fields = ("station",)


@admin.register(ReviewConfig)
class ReviewConfigAdmin(admin.ModelAdmin):
    list_display = ("station", "start_after", "enabled_at", "updated_at")
    search_fields = ("station",)


@admin.register(ReviewItem)
class ReviewItemAdmin(admin.ModelAdmin):
    list_display = ("station", "number", "state", "claimed_at", "created_at")
    list_filter = ("station", "state")
    search_fields = ("station", "comment", "token")
    readonly_fields = (
        "station",
        "number",
        "state",
        "comment",
        "snapshot",
        "token",
        "claimed_at",
        "created_at",
    )

    def has_add_permission(self, request):
        return False


@admin.register(ReviewOutcome)
class ReviewOutcomeAdmin(admin.ModelAdmin):
    list_display = ("station", "number", "verdict", "closed_at")
    list_filter = ("station", "verdict")
    search_fields = ("station", "remark", "token")
    readonly_fields = (
        "station",
        "number",
        "verdict",
        "remark",
        "token",
        "item",
        "closed_at",
    )

    def has_add_permission(self, request):
        return False
