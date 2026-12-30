"""Resolve an ERP search result before comparing any supplier prices."""

from typing import NamedTuple
from unicodedata import normalize


SPEC_FIELDS = ("manufacturer", "manufacturerPartNumber", "model", "packageType",
               "temperatureGrade", "specification", "unit")


class PartMatch(NamedTuple):
    parts: list[dict]
    needs_confirmation: bool


def _key(value: str | None) -> str:
    return " ".join(normalize("NFKC", value or "").casefold().split())


def match_parts(query: str, parts: list[dict]) -> PartMatch:
    """A search hit is only a suggestion until its identity is unambiguous."""
    term = _key(query)
    if not term or not parts:
        return PartMatch([], False)
    codes = [part for part in parts if _key(part.get("partCode")) == term]
    if codes:
        return PartMatch(codes, len({part.get("id") for part in codes}) > 1)

    def matches(part: dict, fields: tuple[str, ...]) -> bool:
        package = _key(part.get("packageType"))
        for field in fields:
            value = _key(part.get(field))
            if value and (term == value or (package and term == f"{value} {package}")):
                return True
        return False

    exact = [part for part in parts if matches(part, ("manufacturerPartNumber", "model"))]
    if not exact:
        exact = [part for part in parts if matches(part, ("name",))]
    if not exact:
        return PartMatch(parts, True)
    # Supplier-specific ERP codes may represent the very same physical part.
    specs = {tuple(_key(p.get(field)) for field in SPEC_FIELDS) for p in exact}
    return PartMatch(exact, len(specs) != 1)
