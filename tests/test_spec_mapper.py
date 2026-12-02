"""Tests for spec_mapper.validate: Claude only proposes, code decides."""

from __future__ import annotations

from backend.app.services.spec_mapper import ProposedValue, validate

ATTRS = [
    {
        "id": "DISPLAY_SIZE",
        "name": "Tamaño de la pantalla",
        "value_type": "number_unit",
        "allowed_units": [{"id": '"', "name": '"'}, {"id": "cm", "name": "cm"}],
    },
    {
        "id": "TOTAL_CAPACITY",
        "name": "Capacidad total",
        "value_type": "number_unit",
        "allowed_units": [{"id": "L", "name": "L"}, {"id": "mL", "name": "mL"}],
    },
    {
        "id": "COLOR",
        "name": "Color",
        "value_type": "string",
        "values": [{"id": "52049", "name": "Negro"}, {"id": "52055", "name": "Blanco"}],
    },
    {
        "id": "WITH_WIFI",
        "name": "Con Wi-Fi",
        "value_type": "boolean",
        "values": [{"id": "242085", "name": "Sí"}, {"id": "242084", "name": "No"}],
    },
    {"id": "LINE", "name": "Línea", "value_type": "string"},
    {"id": "ACCESSORIES_NUMBER", "name": "Cantidad de accesorios", "value_type": "number"},
]
SPECS = (
    ("Tamaño de la pantalla", "1.34"),
    ("Capacidad", "2 lt"),
    ("Color", "negro"),
    ("Cuenta con wifi", "Sí"),
    ("Familia", "QLED"),
    ("Incluye", "1 vaso, motor"),
)


def _p(attr: str, value: str, spec: str) -> ProposedValue:
    return ProposedValue(attribute_id=attr, value=value, source_spec_name=spec)


def test_grounded_values_are_kept_in_ml_shape() -> None:
    kept = validate(
        [
            _p("DISPLAY_SIZE", '1.34 "', "Tamaño de la pantalla"),
            _p("TOTAL_CAPACITY", "2 L", "Capacidad"),
            _p("COLOR", "Negro", "Color"),
            _p("WITH_WIFI", "Sí", "Cuenta con wifi"),
            _p("LINE", "QLED", "Familia"),
        ],
        ATTRS,
        SPECS,
    )
    assert kept == [
        {"id": "DISPLAY_SIZE", "value_name": '1.34 "'},
        {"id": "TOTAL_CAPACITY", "value_name": "2 L"},
        {"id": "COLOR", "value_id": "52049", "value_name": "Negro"},
        {"id": "WITH_WIFI", "value_id": "242085", "value_name": "Sí"},
        {"id": "LINE", "value_name": "QLED"},
    ]


def test_unit_conversion_is_allowed() -> None:
    assert validate([_p("TOTAL_CAPACITY", "2000 mL", "Capacidad")], ATTRS, SPECS) == [
        {"id": "TOTAL_CAPACITY", "value_name": "2000 mL"}
    ]


def test_guesses_are_dropped() -> None:
    kept = validate(
        [
            _p("DISPLAY_SIZE", '1.5 "', "Tamaño de la pantalla"),  # not what the spec says
            _p("TOTAL_CAPACITY", "2 litros", "Capacidad"),  # unit not allowed
            _p("COLOR", "Azul", "Color"),  # not an allowed value
            _p("COLOR", "Blanco", "Color"),  # allowed but not in the spec
            _p("LINE", "Classic", "Modelo"),  # spec doesn't exist
            _p("WITH_WIFI", "No", "Familia"),  # spec isn't a yes/no
            _p("ACCESSORIES_NUMBER", "3", "Incluye"),  # number not in the spec
            _p("SOMETHING_ELSE", "x", "Color"),  # not a missing attribute
        ],
        ATTRS,
        SPECS,
    )
    assert kept == []


def test_first_value_per_attribute_wins() -> None:
    kept = validate([_p("COLOR", "Negro", "Color"), _p("COLOR", "Negro", "Color")], ATTRS, SPECS)
    assert len(kept) == 1


def test_only_thousandfold_conversions() -> None:
    assert validate([_p("TOTAL_CAPACITY", "20 L", "Capacidad")], ATTRS, SPECS) == []
