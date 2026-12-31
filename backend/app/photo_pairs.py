"""Match each photo with the ones likely to show the same thing, not with every other photo."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from pathlib import Path
import sqlite3

import numpy as np

from app.phone_positions import PhonePositionsError, load_phone_positions

# Matching every pair of fewer photos than this takes only a few seconds.
MINIMUM_PHOTOS = 60
# Two photos of the same spot from directions further apart than this share almost no features.
MAXIMUM_ANGLE_DEGREES = 75.0
# Each photo's best candidates by direction and distance. Only larger captures reach this limit.
MAXIMUM_CANDIDATES = 60
# Photos are about half a second apart, so this many before and after always overlap a photo.
NEIGHBORS_IN_ORDER = 3
# People turn the phone less than this between two photos; the phone losing its place looks like more.
MAXIMUM_TURN_DEGREES = 60.0
# Half of the photos must be further than this from the middle of the camera path. A phone that
# stayed closer watched the object turn instead, and its positions say nothing about the views.
MINIMUM_SPREAD_METERS = 0.2
# COLMAP keeps a pair only with this many shared points that agree on one camera movement.
MINIMUM_SHARED_POINTS = 15
# Photos with fewer matching partners than this, or cut off from the rest, are tried against every photo.
MINIMUM_PARTNERS = 10
MAXIMUM_LOOSE_SHARE = 0.2
_PAIR_ID_BASE = 2147483647  # COLMAP numbers a pair as first image ID * this + second image ID.

Pairs = list[tuple[str, str]]


def match_photos(
    scan_dir: Path, every_pair: list[str], execute: Callable[[str, list[str]], None], *,
    candidates: int = MAXIMUM_CANDIDATES, pair_lists: Path | None = None,
) -> dict[str, object]:
    """Match the likely pairs, or every pair when the phone's positions cannot be relied on.

    COLMAP skips pairs that its database already holds, so running ``every_pair``
    after this only does what was left out and ends where it would have alone.
    """
    database = scan_dir / "database.db"

    def match(phase: str, pairs: Pairs) -> None:
        pair_list = (pair_lists or scan_dir / "object_logs") / f"{phase}-pairs.txt"
        pair_list.write_text("".join(f"{first} {second}\n" for first, second in pairs), encoding="utf-8")
        execute(phase, [every_pair[0], "matches_importer", *every_pair[2:],
                        "--match_type", "pairs", "--match_list_path", str(pair_list)])

    try:
        names = sorted(name for name, in _read(database, "SELECT name FROM images"))
        pairs = likely_pairs(scan_dir, names, candidates)
        match("matching-nearby", pairs)
        loose = loosely_matched_photos(database)
        if len(loose) > len(names) * MAXIMUM_LOOSE_SHARE:
            raise PhonePositionsError(f"{len(loose)} of {len(names)} photos matched too few of the photos near them")
        if loose:
            extra = [(first, second) for index, first in enumerate(names) for second in names[index + 1:]
                     if first in loose or second in loose]
            match("matching-loose", extra)
            pairs = sorted({*pairs, *extra})
    except (PhonePositionsError, RuntimeError, sqlite3.Error) as error:
        execute("matching", every_pair)
        return {"matched": "every_pair", "reason": str(error)}
    return {"matched": "likely_pairs", "photo_count": len(names), "pair_count": len(pairs),
            "every_pair_count": len(names) * (len(names) - 1) // 2, "loose_photos": sorted(loose)}


def likely_pairs(scan_dir: Path, names: list[str], candidates: int = MAXIMUM_CANDIDATES) -> Pairs:
    """Pairs of photos facing a similar way from nearby, by where the phone says they were taken.

    Raises ``PhonePositionsError`` when every pair should be matched instead.
    """
    count = len(names)
    if count < MINIMUM_PHOTOS:
        raise PhonePositionsError(f"{count} photos are few enough to match every pair")
    if any(name.startswith("#") or name.split() != [name] for name in names):
        raise PhonePositionsError("a photo name cannot be written in a list of pairs")
    positions = load_phone_positions(scan_dir)
    placed = np.array([index for index, name in enumerate(names) if name in positions])
    if len(placed) < MINIMUM_PHOTOS:
        raise PhonePositionsError("too few photos have a usable phone position")
    direction = np.array([positions[names[index]].rotation[2] for index in placed])
    center = np.array([positions[names[index]].center for index in placed])
    angle = np.degrees(np.arccos(np.clip(direction @ direction.T, -1, 1)))
    turn = angle[np.arange(len(placed) - 1), np.arange(1, len(placed))].max()
    if turn > MAXIMUM_TURN_DEGREES:
        raise PhonePositionsError(f"the phone turned {turn:.0f} degrees between two photos, as when it loses its place")

    spread = np.median(np.linalg.norm(center - np.median(center, axis=0), axis=1))
    if spread < MINIMUM_SPREAD_METERS:
        raise PhonePositionsError(f"the phone moved only about {spread:.2f} m around the middle of its path")

    distance = np.linalg.norm(center[:, None] - center[None], axis=2)
    unlikeness = angle / MAXIMUM_ANGLE_DEGREES + distance / spread
    unlikeness[angle > MAXIMUM_ANGLE_DEGREES] = np.inf
    np.fill_diagonal(unlikeness, np.inf)
    ranks = unlikeness.argsort(axis=1, kind="stable").argsort(axis=1, kind="stable")
    # A photo without a position could show anything, so it stays paired with every other photo.
    chosen = np.ones((count, count), dtype=bool)
    chosen[np.ix_(placed, placed)] = (ranks < candidates) & np.isfinite(unlikeness)
    order = np.arange(count)
    chosen |= np.abs(order[:, None] - order) <= NEIGHBORS_IN_ORDER
    first, second = np.nonzero(np.triu(chosen | chosen.T, 1))
    return [(names[a], names[b]) for a, b in zip(first, second)]


def loosely_matched_photos(database: Path) -> set[str]:
    """Photos with few matching partners, or not linked to the largest group of matching photos."""
    names = dict(_read(database, "SELECT image_id, name FROM images"))
    found = _read(database, f"SELECT pair_id FROM two_view_geometries WHERE rows >= {MINIMUM_SHARED_POINTS}")
    partners: dict[int, set[int]] = {image: set() for image in names}
    for (pair,) in found:
        first, second = divmod(pair, _PAIR_ID_BASE)
        partners[first].add(second)
        partners[second].add(first)
    linked: set[int] = set()
    unseen = set(partners)
    while unseen:
        group, waiting = set(), [unseen.pop()]
        while waiting:
            image = waiting.pop()
            group.add(image)
            waiting.extend(partners[image] & unseen)
            unseen -= partners[image]
        linked = max(linked, group, key=len)
    return {names[image] for image in partners
            if image not in linked or len(partners[image]) < MINIMUM_PARTNERS}


def _read(database: Path, query: str) -> list[tuple]:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute(query).fetchall()
