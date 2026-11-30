from datetime import timedelta
from decimal import Decimal

import pytest

from apps.bookings.models import TicketStatus
from apps.crew.models import CrewRole
from apps.fleet.models import AirplaneOperationalStatus
from apps.flights.models import Flight, FlightStatus
from apps.integrations.models import OutboxEvent
from apps.maintenance.models import MaintenanceCheckType, MaintenanceSeverity, MaintenanceStatus


@pytest.mark.django_db
def test_crew_scheduling_type_rating_rest_period_and_readiness(auth_client, users, flight_setup):
    """Verify crew CRUD, RBAC, pilot type-rating enforcement, 10h rest overlap check, and readiness."""
    sup = auth_client(users["supervisor"])
    checkin = auth_client(users["checkin"])
    gate = auth_client(users["gate"])
    flight = flight_setup["flight"]

    # RBAC: Gate cannot access crew endpoints; Check-in can GET but not POST
    assert gate.get("/api/v1/staff/crew/").status_code == 403
    assert checkin.get("/api/v1/staff/crew/").status_code == 200
    assert (
        checkin.post(
            "/api/v1/staff/crew/",
            {"employee_code": "CPT-NO", "first_name": "No", "last_name": "Perm", "role": "CAPTAIN"},
            format="json",
        ).status_code
        == 403
    )

    # Create Captain rated for Boeing 737, First Officer rated for Airbus only, and Cabin Lead
    cpt_resp = sup.post(
        "/api/v1/staff/crew/",
        {
            "employee_code": "CPT-737",
            "first_name": "Elena",
            "last_name": "Pilot",
            "role": CrewRole.CAPTAIN,
            "license_number": "ATPL-100",
            "qualified_models": ["Boeing 737"],
        },
        format="json",
    )
    assert cpt_resp.status_code == 201
    cpt_id = cpt_resp.data["id"]

    fo_wrong_resp = sup.post(
        "/api/v1/staff/crew/",
        {
            "employee_code": "FO-320",
            "first_name": "Bob",
            "last_name": "Airbus",
            "role": CrewRole.FIRST_OFFICER,
            "qualified_models": ["Airbus A320neo"],
        },
        format="json",
    )
    assert fo_wrong_resp.status_code == 201
    fo_wrong_id = fo_wrong_resp.data["id"]

    fo_ok_resp = sup.post(
        "/api/v1/staff/crew/",
        {
            "employee_code": "FO-737",
            "first_name": "Sam",
            "last_name": "Copilot",
            "role": CrewRole.FIRST_OFFICER,
            "qualified_models": ["Boeing 737"],
        },
        format="json",
    )
    assert fo_ok_resp.status_code == 201
    fo_ok_id = fo_ok_resp.data["id"]

    # Wrong aircraft type rating rejected (400)
    bad_rating = sup.post(
        f"/api/v1/staff/flights/{flight.id}/crew/",
        {"crew_member_id": fo_wrong_id},
        format="json",
    )
    assert bad_rating.status_code == 400
    assert "not type-rated" in bad_rating.data["detail"]

    # Assign qualified Captain & First Officer -> flight deck READY
    a1 = sup.post(
        f"/api/v1/staff/flights/{flight.id}/crew/",
        {"crew_member_id": cpt_id},
        format="json",
    )
    assert a1.status_code == 201
    assert OutboxEvent.objects.filter(event_type="crew.assigned").exists()

    # Duplicate assignment rejected (409)
    dup = sup.post(
        f"/api/v1/staff/flights/{flight.id}/crew/",
        {"crew_member_id": cpt_id},
        format="json",
    )
    assert dup.status_code == 409

    a2 = sup.post(
        f"/api/v1/staff/flights/{flight.id}/crew/",
        {"crew_member_id": fo_ok_id},
        format="json",
    )
    assert a2.status_code == 201

    roster = checkin.get(f"/api/v1/staff/flights/{flight.id}/crew/")
    assert roster.status_code == 200
    assert roster.data["readiness"]["ready"] is True
    assert roster.data["readiness"]["total_assigned"] == 2

    # Flight departing 3 hours after flight arrival violates 10-hour minimum rest (409)
    tight_dep = flight.arrival_time + timedelta(hours=3)
    tight_flight = Flight.objects.create(
        flight_number="DA778-TIGHT",
        origin=flight.destination,
        destination=flight.origin,
        airplane=flight.airplane,
        departure_time=tight_dep,
        arrival_time=tight_dep + timedelta(hours=6),
        base_price=Decimal("220.00"),
        gate="B2",
        status=FlightStatus.SCHEDULED,
    )
    rest_conflict = sup.post(
        f"/api/v1/staff/flights/{tight_flight.id}/crew/",
        {"crew_member_id": cpt_id},
        format="json",
    )
    assert rest_conflict.status_code == 409
    assert "minimum rest" in rest_conflict.data["detail"]

    # Flight departing 14 hours after arrival succeeds!
    rested_dep = flight.arrival_time + timedelta(hours=14)
    rested_flight = Flight.objects.create(
        flight_number="DA779-RESTED",
        origin=flight.destination,
        destination=flight.origin,
        airplane=flight.airplane,
        departure_time=rested_dep,
        arrival_time=rested_dep + timedelta(hours=6),
        base_price=Decimal("220.00"),
        gate="B3",
        status=FlightStatus.SCHEDULED,
    )
    rested_ok = sup.post(
        f"/api/v1/staff/flights/{rested_flight.id}/crew/",
        {"crew_member_id": cpt_id},
        format="json",
    )
    assert rested_ok.status_code == 201

    # Remove assignment cleanly (204)
    del_resp = sup.delete(f"/api/v1/staff/flights/{flight.id}/crew/{a2.data['id']}/")
    assert del_resp.status_code == 204
    roster_after = sup.get(f"/api/v1/staff/flights/{flight.id}/crew/")
    assert roster_after.data["readiness"]["ready"] is False


@pytest.mark.django_db
def test_aircraft_maintenance_grounds_plane_and_blocks_scheduling_and_boarding(
    auth_client, users, flight_setup
):
    """Verify AOG maintenance grounds aircraft, blocks flight scheduling & gate boarding, and restores ACTIVE on completion."""
    sup = auth_client(users["supervisor"])
    cust = auth_client(users["customer"])
    checkin = auth_client(users["checkin"])
    gate = auth_client(users["gate"])

    plane = flight_setup["plane"]
    flight = flight_setup["flight"]

    # Book, pay, and check-in a passenger before aircraft is grounded
    b_resp = cust.post(
        "/api/v1/bookings/",
        {
            "flight_id": str(flight.id),
            "seat_type_id": str(flight_setup["eco"].id),
            "contact_email": users["customer"].email,
            "passengers": [{"first_name": "Gnd", "last_name": "Test", "document_number": "G1"}],
        },
        format="json",
    )
    assert b_resp.status_code == 201
    cust.post(
        "/api/v1/payments/charge/",
        {"booking_reference": b_resp.data["booking_reference"], "payment_method": "BALANCE"},
        format="json",
    )
    ticket_code = b_resp.data["tickets"][0]["ticket_code"]
    assert checkin.post("/api/v1/staff/checkin/", {"ticket_code": ticket_code}, format="json").status_code == 200

    # 1. Log AOG_CRITICAL IN_PROGRESS maintenance -> automatically grounds airplane
    m_resp = sup.post(
        "/api/v1/staff/maintenance/",
        {
            "airplane_id": str(plane.id),
            "check_type": MaintenanceCheckType.UNSCHEDULED,
            "severity": MaintenanceSeverity.AOG_CRITICAL,
            "status": MaintenanceStatus.IN_PROGRESS,
            "description": "Hydraulic actuator leak detected during preflight inspection.",
        },
        format="json",
    )
    assert m_resp.status_code == 201
    assert m_resp.data["airplane_status"] == AirplaneOperationalStatus.GROUNDED
    plane.refresh_from_db()
    assert plane.operational_status == AirplaneOperationalStatus.GROUNDED
    assert OutboxEvent.objects.filter(event_type="fleet.airplane_grounded").exists()

    # 2. Hard guard: Supervisor cannot schedule a new flight on grounded airplane
    dep = flight.departure_time + timedelta(days=3)
    sched_blocked = sup.post(
        "/api/v1/staff/flights/",
        {
            "flight_number": "DA-BLOCKED",
            "origin": str(flight_setup["jfk"].id),
            "destination": str(flight_setup["lhr"].id),
            "airplane": str(plane.id),
            "departure_time": dep.isoformat(),
            "arrival_time": (dep + timedelta(hours=7)).isoformat(),
            "base_price": "250.00",
            "gate": "A1",
        },
        format="json",
    )
    assert sched_blocked.status_code == 400
    assert "grounded" in str(sched_blocked.data).lower()

    # 3. Hard guard: Gate Manager cannot board passenger onto grounded aircraft
    board_blocked = gate.post("/api/v1/staff/gate/board/", {"ticket_code": ticket_code}, format="json")
    assert board_blocked.status_code == 400
    assert "grounded" in str(board_blocked.data).lower()

    # 4. Complete maintenance log -> restores ACTIVE & emits return-to-service event
    log_id = m_resp.data["id"]
    comp = sup.post(f"/api/v1/staff/maintenance/{log_id}/complete/")
    assert comp.status_code == 200
    assert comp.data["status"] == MaintenanceStatus.COMPLETED
    assert comp.data["airplane_status"] == AirplaneOperationalStatus.ACTIVE
    assert OutboxEvent.objects.filter(event_type="fleet.airplane_returned_to_service").exists()

    # Completing twice fails cleanly (400)
    assert sup.post(f"/api/v1/staff/maintenance/{log_id}/complete/").status_code == 400

    # Boarding and scheduling now succeed!
    board_ok = gate.post("/api/v1/staff/gate/board/", {"ticket_code": ticket_code}, format="json")
    assert board_ok.status_code == 200
    assert board_ok.data["status"] == TicketStatus.BOARDED

    # Supervisor manual status PATCH works cleanly
    patch_resp = sup.patch(
        f"/api/v1/staff/airplanes/{plane.id}/status/",
        {"operational_status": AirplaneOperationalStatus.IN_MAINTENANCE},
        format="json",
    )
    assert patch_resp.status_code == 200
    assert patch_resp.data["operational_status"] == AirplaneOperationalStatus.IN_MAINTENANCE

    # List filter by airplane_id works
    listed = checkin.get(f"/api/v1/staff/maintenance/?airplane_id={plane.id}")
    assert listed.status_code == 200
    assert len(listed.data) == 1
