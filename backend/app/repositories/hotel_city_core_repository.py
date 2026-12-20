"""Persistence for provider-verified city-center POIs.

The multi-area hotel flow needs a stable city reference that is distinct from
the current trip's attraction centroid.  This repository intentionally stores
only provider-verified identities and coordinates.  Model proposals never
reach the database directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import uuid

from ..db import Database


@dataclass(frozen=True)
class HotelCityCore:
    id: str
    city: str
    name: str
    amap_poi_id: str
    longitude: float
    latitude: float
    source_kind: str
    source_ref: str
    verified_at: str

class HotelCityCoreRepository:
    """Read/write the small verified city-core cache.

    ``list_verified`` is deterministic (name then id), which is important for
    reproducible route budgets and for choosing one primary core when a city
    has more than one accepted landmark.
    """

    def __init__(self, database: Database) -> None:
        self.database = database

    def list_verified(self, city: str, *, limit: int = 3) -> list[HotelCityCore]:
        city = str(city or "").strip()
        if not city or limit <= 0:
            return []
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT id,city,name,amap_poi_id,longitude,latitude,
                          source_kind,source_ref,verified_at
                     FROM hotel_city_cores
                    WHERE city=?
                    ORDER BY name,id
                    LIMIT ?""",
                (city, min(int(limit), 3)),
            ).fetchall()
        return [
            HotelCityCore(
                id=row["id"],
                city=row["city"],
                name=row["name"],
                amap_poi_id=row["amap_poi_id"],
                longitude=float(row["longitude"]),
                latitude=float(row["latitude"]),
                source_kind=row["source_kind"],
                source_ref=row["source_ref"],
                verified_at=row["verified_at"],
            )
            for row in rows
        ]

    def save_verified(
        self,
        city: str,
        *,
        name: str,
        amap_poi_id: str,
        longitude: float,
        latitude: float,
        source_kind: str,
        source_ref: str,
        verified_at: str | None = None,
    ) -> HotelCityCore:
        city = str(city or "").strip()
        name = str(name or "").strip()
        amap_poi_id = str(amap_poi_id or "").strip()
        source_kind = str(source_kind or "provider_verified").strip()
        source_ref = str(source_ref or "").strip()
        if not city or not name or not amap_poi_id or not source_ref:
            raise ValueError("verified city core identity and source are required")
        if source_kind not in {"provider_verified", "llm_verified"}:
            raise ValueError("invalid city core source kind")
        verified_at = verified_at or datetime.now(timezone.utc).isoformat()
        core_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"hotel-city-core:{city}:{amap_poi_id}"))
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                """INSERT INTO hotel_city_cores
                       (id,city,name,amap_poi_id,longitude,latitude,source_kind,
                        source_ref,verified_at,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(city,amap_poi_id) DO UPDATE SET
                        name=excluded.name,
                        longitude=excluded.longitude,
                        latitude=excluded.latitude,
                        source_kind=excluded.source_kind,
                        source_ref=excluded.source_ref,
                        verified_at=excluded.verified_at,
                        updated_at=excluded.updated_at""",
                (
                    core_id,
                    city,
                    name,
                    amap_poi_id,
                    float(longitude),
                    float(latitude),
                    source_kind,
                    source_ref,
                    verified_at,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                """SELECT id,city,name,amap_poi_id,longitude,latitude,
                          source_kind,source_ref,verified_at
                     FROM hotel_city_cores
                    WHERE city=? AND amap_poi_id=?""",
                (city, amap_poi_id),
            ).fetchone()
        if row is None:  # pragma: no cover - defensive against a broken driver
            raise RuntimeError("verified city core was not persisted")
        return HotelCityCore(
            id=row["id"],
            city=row["city"],
            name=row["name"],
            amap_poi_id=row["amap_poi_id"],
            longitude=float(row["longitude"]),
            latitude=float(row["latitude"]),
            source_kind=row["source_kind"],
            source_ref=row["source_ref"],
            verified_at=row["verified_at"],
        )
