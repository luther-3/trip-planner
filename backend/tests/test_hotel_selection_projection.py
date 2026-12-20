from types import SimpleNamespace

from app.api.routes.trips import get_trip
from app.models.schemas import Hotel, Location, Meal
from app.services.hotel_selection_projection import selected_hotel_metadata
from test_hotel_thin_flow import _finalizable_flow


def test_selected_hotel_provenance_survives_meal_versions_but_not_a_hotel_change(tmp_path):
    database, service, session, shortlist, digest, token = _finalizable_flow(tmp_path)
    trips = service.trips
    with database.connect() as connection:
        trip_id = connection.execute("SELECT trip_id FROM hotel_search_sessions WHERE id=?", (session,)).fetchone()[0]
    original = trips.get_current_snapshot(trip_id)
    assert selected_hotel_metadata(database, original) is None
    selection = service.select_final_hotel(
        session, selection_token=token, expected_shortlist_id=shortlist,
        expected_digest=digest, idempotency_key="selection-provenance-key",
    )
    with database.transaction() as connection:
        connection.execute("UPDATE hotel_properties SET longitude=106.55,latitude=29.55 WHERE id=(SELECT property_id FROM hotel_list_candidates WHERE id=?)", (token,))
        row = connection.execute("SELECT p.* FROM hotel_properties p JOIN hotel_list_candidates c ON c.property_id=p.id WHERE c.id=?", (token,)).fetchone()
        hotel = Hotel(name=row["canonical_name"], location=Location(longitude=106.55, latitude=29.55))
        plan = original.plan.model_copy(update={"days": [day.model_copy(update={"hotel": hotel}) for day in original.plan.days]})
        final = trips.create_finalized_child_version_in_connection(
            connection, trip_id, expected_version_id=original.version_id,
            expected_plan_hash=original.plan_hash, plan=plan, job_id=None,
        )
        connection.execute("UPDATE hotel_shortlist_confirmations SET result_trip_version_id=?,finalization_status='succeeded' WHERE id=?", (final.version_id, selection["confirmation_id"]))
    assert selected_hotel_metadata(database, final)["status"] == "user_selected"
    meal_plan = final.plan.model_copy(update={"days": [day.model_copy(update={"meals": [Meal(type="lunch", name="新餐食")]}) for day in final.plan.days]})
    with database.transaction() as connection:
        meal_version = trips.create_finalized_child_version_in_connection(
            connection, trip_id, expected_version_id=final.version_id,
            expected_plan_hash=final.plan_hash, plan=meal_plan, job_id=None,
        )
    metadata = selected_hotel_metadata(database, meal_version)
    assert metadata["source_version_id"] == final.version_id
    response = get_trip(trip_id, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        trip_repository=trips, database=database, planning_repository=None,
    ))))
    assert response.hotel_selection == metadata
    changed = meal_version.plan.model_copy(update={"days": [day.model_copy(update={"hotel": Hotel(name="另一个酒店", location=hotel.location)}) for day in meal_version.plan.days]})
    with database.transaction() as connection:
        changed_version = trips.create_finalized_child_version_in_connection(
            connection, trip_id, expected_version_id=meal_version.version_id,
            expected_plan_hash=meal_version.plan_hash, plan=changed, job_id=None,
        )
    assert selected_hotel_metadata(database, changed_version) is None
