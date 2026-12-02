"""Map a source store's spec table onto missing MercadoLibre attributes
with Claude, then re-check every value in code.

Why: on 2026-12-02, 47 live listings missed 140 "características
principales" that their own store page (Alkosto/Falabella) does state,
just under another name — Falabella's "Tamaño de la pantalla: 1.34" is
ML's DISPLAY_SIZE, "Capacidad: 2 lt" is TOTAL_CAPACITY. The exact-name
matcher (category_lookup.match_specifications) found 11 of them. Owner
approved a Claude call for it (ANTHROPIC_API_KEY repo secret).

Claude only proposes; a value is kept only when
  - its attribute is one of the missing ones,
  - it names the store spec it came from, and that spec exists,
  - the value is grounded in that spec's text (its number, or its words),
  - for a list attribute, it is one of ML's own allowed values, and for a
    number_unit, the unit is one of ML's allowed units.
Anything else is dropped rather than guessed.

First live run (2026-12-02): 28 values on 23 listings; 2 were the store's
own typos copied faithfully (Falabella "Capacidad: 14Litros" on a
blender) — removed by hand, and the prompt now asks to skip implausible
values.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

from backend.app.core.config import get_settings
from backend.app.core.logging import get_logger
from backend.app.services.category_lookup import _normalize

logger = get_logger(__name__)

_SYSTEM = (
    "You fill in MercadoLibre Colombia product attributes from the seller's "
    "source store spec table. Use only facts the spec table states for this "
    "exact product; never use general knowledge about the product or brand. "
    "For an attribute with allowed values, answer with one of them exactly. "
    "For a number with units, answer '<number> <unit>' using an allowed unit, "
    "converting only when the spec gives another unit of the same measure. "
    "Leave out any attribute the specs don't state; an empty list is a fine answer. "
    "Store spec tables have typos: leave out any value that is implausible for "
    "this kind of product (e.g. a 14 L household blender jar, a 118 L food processor)."
)


class ProposedValue(BaseModel):
    attribute_id: str
    value: str
    source_spec_name: str


class ProposedValues(BaseModel):
    values: list[ProposedValue]


def _describe(attr: dict[str, Any]) -> str:
    line = f"- {attr['id']} ({attr.get('name')}), type {attr.get('value_type')}"
    values = [v["name"] for v in attr.get("values") or []]
    if values:
        line += f"; allowed values: {', '.join(values[:60])}"
    units = [u["name"] for u in attr.get("allowed_units") or []]
    if units:
        line += f"; allowed units: {', '.join(units)}"
    return line


def ask_claude(
    title: str, specs: tuple[tuple[str, str], ...], attrs: list[dict[str, Any]]
) -> list[ProposedValue] | None:
    """Claude's proposals; None when not configured or the call failed."""
    settings = get_settings()
    if not settings.anthropic_api_key:
        logger.warning("Spec mapping skipped: ANTHROPIC_API_KEY is not set (or empty).")
        return None
    import anthropic

    client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
    spec_lines = "\n".join(f"- {name}: {value}" for name, value in specs)
    prompt = (
        f"Product: {title}\n\nSource store specs:\n{spec_lines}\n\n"
        f"Missing MercadoLibre attributes:\n"
        + "\n".join(_describe(a) for a in attrs)
        + "\n\nFor each attribute the specs state, give its value and the exact "
        "spec name it comes from."
    )
    try:
        response = client.beta.messages.parse(
            model=settings.anthropic_spec_model,
            max_tokens=4000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low"},
            system=_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_format=ProposedValues,
        )
    except anthropic.APIStatusError as exc:
        logger.warning("Spec mapping call failed (%s): %s", exc.status_code, exc.message)
        return None
    except anthropic.APIConnectionError as exc:
        logger.warning("Spec mapping call failed: %s", exc)
        return None
    if response.stop_reason == "refusal" or response.parsed_output is None:
        return None
    return response.parsed_output.values


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def _numbers(text: str) -> set[float]:
    return {float(n.replace(",", ".")) for n in _NUMBER.findall(text)}


def _grounded(value: str, spec_value: str) -> bool:
    """Every number in `value` appears in the spec (or ×1000 / ÷1000, the
    L↔mL, kg↔g conversion), or, with no numbers, its words do. ×10/×100
    were allowed at first; dropped 2026-12-02 as too loose."""
    numbers = _numbers(value)
    if numbers:
        have = _numbers(spec_value)
        factors = (1, 1000, 0.001)
        return all(any(abs(n - h * f) < 1e-6 for h in have for f in factors) for n in numbers)
    words = [w for w in re.findall(r"[a-z]+", _normalize(value)) if len(w) > 2]
    spec = _normalize(spec_value)
    return bool(words) and all(w in spec for w in words)


def validate(
    proposals: list[ProposedValue],
    attrs: list[dict[str, Any]],
    specs: tuple[tuple[str, str], ...],
) -> list[dict[str, Any]]:
    by_id = {a["id"]: a for a in attrs}
    spec_by_name = {_normalize(n): v for n, v in specs}
    kept: list[dict[str, Any]] = []
    for p in proposals:
        attr = by_id.get(p.attribute_id)
        spec_value = spec_by_name.get(_normalize(p.source_spec_name))
        value = p.value.strip()
        if attr is None or spec_value is None or not value:
            continue
        if p.attribute_id in {k["id"] for k in kept}:
            continue
        allowed = attr.get("values") or []
        if allowed:
            match = next((v for v in allowed if _normalize(v["name"]) == _normalize(value)), None)
            if match is None:
                continue
            # An allowed value still has to be what the spec says; a
            # yes/no only from a spec that itself answers yes/no.
            if attr.get("value_type") == "boolean":
                answer = re.findall(r"[a-z]+", _normalize(spec_value))[:1]
                if answer != [_normalize(match["name"])]:
                    continue
            elif not _grounded(match["name"], spec_value):
                continue
            kept.append({"id": attr["id"], "value_id": match["id"], "value_name": match["name"]})
            continue
        if attr.get("value_type") == "number_unit":
            units = {u["name"] for u in attr.get("allowed_units") or []}
            parts = value.rsplit(" ", 1)
            if len(parts) != 2 or parts[1] not in units or not _NUMBER.fullmatch(parts[0]):
                continue
        elif attr.get("value_type") == "number":
            if not _NUMBER.fullmatch(value):
                continue
        if not _grounded(value, spec_value):
            continue
        kept.append({"id": attr["id"], "value_name": value})
    return kept


def map_specifications(
    title: str,
    specs: tuple[tuple[str, str], ...],
    attrs: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """Checked attribute values for `attrs` from `specs` (empty when
    nothing can be stated with confidence); None when Claude couldn't be
    asked, so the caller tries again another night."""
    if not specs or not attrs:
        return []
    proposals = ask_claude(title, specs, attrs)
    if proposals is None:
        return None
    return validate(proposals, attrs, specs)
