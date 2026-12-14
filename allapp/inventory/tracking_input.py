"""Normalize optional tracking fields before DRF checks their type and format."""

from collections.abc import Mapping

from rest_framework import serializers

TRACKING_SETTINGS = (
    "batch_control",
    "expiry_control",
    "serial_control",
    "expiry_basis",
    "shelf_life_days",
    "inbound_valid_days",
    "expiry_warning_days",
)


class ProductSwitch(serializers.BooleanField):
    """Keep an omitted multipart control absent, just like an omitted JSON field."""

    default_empty_html = serializers.empty


def omit_blank_fields(data, fields, *, keep_null=()):
    """Use endpoint defaults for empty inputs without swallowing false, zero or invalid dates."""
    if not isinstance(data, Mapping):
        return data
    blanks = [
        key
        for key in fields
        if key in data
        and (
            (data[key] is None and key not in keep_null)
            or (isinstance(data[key], str) and not data[key].strip())
        )
    ]
    if blanks:
        data = data.copy()
        for key in blanks:
            data.pop(key)
    return data


class TrackingInput(serializers.Serializer):
    """Treat blank JSON form fields like omitted fields, including on retries."""

    tracking_fields = (
        "lot_no",
        "batch_no",
        "serial_no",
        "mfg_date",
        "exp_date",
        "production_date",
        "expiry_date",
    )

    def to_internal_value(self, data):
        return super().to_internal_value(omit_blank_fields(data, self.tracking_fields))
