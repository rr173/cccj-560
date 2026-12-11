"""Django admin for physical instruments and their attribution history.

The JSON HTTP API and the ``calibration_instrument`` management command are
the primary operational interfaces; this admin registration gives
administrators a browsable view when the host project enables
``django.contrib.admin``.
"""

from django.contrib import admin

from calibration.models import Device, Instrument, InstrumentEvent, InstrumentMove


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
