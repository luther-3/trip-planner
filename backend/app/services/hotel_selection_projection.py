"""Read-only provenance for a selected hotel across meal-only child versions."""

from contextlib import closing

from .entity_resolution import normalize_name


def selected_hotel_metadata(database, snapshot) -> dict | None:
    with closing(database.connect()) as connection:
        return selected_hotel_metadata_in_connection(connection, snapshot)


def selected_hotel_metadata_in_connection(connection, snapshot) -> dict | None:
    """Apply the same selected-hotel provenance projection on a caller snapshot."""
    rows = connection.execute(
        """WITH RECURSIVE ancestors(id,parent_version_id,depth) AS (
            SELECT id,parent_version_id,0 FROM trip_versions WHERE id=? AND trip_id=?
            UNION ALL
            SELECT p.id,p.parent_version_id,a.depth+1 FROM trip_versions p
            JOIN ancestors a ON p.id=a.parent_version_id
            WHERE p.trip_id=? AND a.depth<64
        )
        SELECT c.result_trip_version_id,e.property_id,p.canonical_name,p.longitude,p.latitude
        FROM ancestors a
        JOIN hotel_shortlist_confirmations c ON c.result_trip_version_id=a.id
        JOIN hotel_shortlist_entries e ON e.shortlist_version_id=c.shortlist_version_id
            AND e.candidate_id=c.selected_candidate_id
        JOIN hotel_properties p ON p.id=e.property_id
        JOIN hotel_shortlist_versions v ON v.id=c.shortlist_version_id
        JOIN hotel_list_batches b ON b.id=v.batch_id
        JOIN hotel_search_sessions s ON s.id=b.session_id
        WHERE c.finalization_status='succeeded' AND s.trip_id=?
        ORDER BY a.depth LIMIT 1""",
        (snapshot.version_id, snapshot.trip_id, snapshot.trip_id, snapshot.trip_id),
    ).fetchall()
    if not rows or not snapshot.plan.days:
        return None
    row = rows[0]
    if row["longitude"] is None or row["latitude"] is None:
        return None
    for day in snapshot.plan.days:
        hotel = day.hotel
        if (
            hotel is None or hotel.location is None
            or normalize_name(hotel.name) != normalize_name(row["canonical_name"])
            or abs(hotel.location.longitude - row["longitude"]) > 0.00001
            or abs(hotel.location.latitude - row["latitude"]) > 0.00001
        ):
            return None
    return {
        "status": "user_selected", "name": row["canonical_name"],
        "property_id": row["property_id"], "source_version_id": row["result_trip_version_id"],
    }
