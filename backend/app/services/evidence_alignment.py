"""Deterministically align extracted evidence text to its immutable source."""

from dataclasses import dataclass


@dataclass(frozen=True)
class EvidenceAlignment:
    start: int
    end: int
    status: str


def _without_unicode_whitespace(value: str) -> tuple[str, list[int]]:
    """Return non-whitespace text and each character's original offset.

    ``str.isspace`` follows Unicode's whitespace table and, importantly, does
    not normalize punctuation, compatibility characters, or spelling.  The
    offsets let the caller recover the exact source slice after matching the
    compact representation.
    """

    characters: list[str] = []
    offsets: list[int] = []
    for index, character in enumerate(value):
        if character.isspace():
            continue
        characters.append(character)
        offsets.append(index)
    return "".join(characters), offsets


def align_hotel_name_evidence(source_text: str, hotel_name: str) -> EvidenceAlignment:
    """Uniquely align a hotel name while ignoring only Unicode whitespace.

    OCR frequently inserts a line break in the middle of a hotel name.  This
    helper intentionally has a much narrower contract than ``align_evidence``:
    it never trusts model offsets, never repairs spelling, and never chooses
    between repeated names.  A successful range is expressed in the original
    source coordinates so ``source_text[start:end]`` retains any OCR newline.
    """

    if not isinstance(hotel_name, str):
        return EvidenceAlignment(-1, -1, "missing")
    compact_name, _ = _without_unicode_whitespace(hotel_name)
    if not compact_name:
        return EvidenceAlignment(-1, -1, "missing")

    compact_source, offsets = _without_unicode_whitespace(source_text)
    positions: list[int] = []
    cursor = 0
    while True:
        position = compact_source.find(compact_name, cursor)
        if position < 0:
            break
        positions.append(position)
        cursor = position + 1
    if not positions:
        return EvidenceAlignment(-1, -1, "missing")
    if len(positions) != 1:
        return EvidenceAlignment(-1, -1, "ambiguous")

    position = positions[0]
    start = offsets[position]
    end = offsets[position + len(compact_name) - 1] + 1
    return EvidenceAlignment(start, end, "relocated")


def align_evidence(
    source_text: str,
    evidence_text: str,
    proposed_start: int,
    proposed_end: int,
) -> EvidenceAlignment:
    """Keep an exact range or repair it only when the source match is unique.

    Repeated evidence is deliberately left ambiguous: guessing which occurrence the
    model meant would break evidence traceability.
    """
    if (
        0 <= proposed_start < proposed_end <= len(source_text)
        and source_text[proposed_start:proposed_end] == evidence_text
    ):
        return EvidenceAlignment(proposed_start, proposed_end, "exact")

    positions: list[int] = []
    cursor = 0
    while True:
        position = source_text.find(evidence_text, cursor)
        if position < 0:
            break
        positions.append(position)
        cursor = position + 1
    if not positions:
        return EvidenceAlignment(proposed_start, proposed_end, "missing")
    if len(positions) == 1:
        return EvidenceAlignment(
            positions[0], positions[0] + len(evidence_text), "relocated"
        )

    ranked = sorted((abs(position - proposed_start), position) for position in positions)
    tolerance = max(8, len(evidence_text))
    if ranked[0][0] <= tolerance and ranked[0][0] < ranked[1][0]:
        position = ranked[0][1]
        return EvidenceAlignment(position, position + len(evidence_text), "relocated")
    return EvidenceAlignment(proposed_start, proposed_end, "ambiguous")
