import logging
import smtplib
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.core.mail import EmailMessage, send_mail
from django.utils import timezone

from .models import EmailLog

logger = logging.getLogger(__name__)


def _should_retry_smtp(task_self, exc: Exception) -> bool:
    """Retry transient SMTP/network errors when running inside a real Celery worker."""
    if not isinstance(exc, (smtplib.SMTPException, OSError)):
        return False
    if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        return False
    req = getattr(task_self, "request", None)
    if not req or not getattr(req, "id", None):
        return False
    return int(getattr(req, "retries", 0)) < int(getattr(task_self, "max_retries", 0))


@shared_task(bind=True, max_retries=3, name="notifications.send_booking_confirmation_email")
def send_booking_confirmation_email(
    self,
    booking_id: str,
    generated_password: str | None = None,
    invoice_number: str | None = None,
    *,
    password_setup_uid: str | None = None,
    password_setup_token: str | None = None,
) -> dict:
    from apps.bookings.models import Booking, TicketStatus
    from apps.bookings.pdf import generate_boarding_pass_pdf, generate_invoice_pdf

    booking = (
        Booking.objects.select_related("user", "discount")
        .prefetch_related(
            "tickets__flight__origin",
            "tickets__flight__destination",
            "tickets__passenger",
            "tickets__seat_type",
            "tickets__ticket_options__option",
            "payments",
        )
        .get(pk=booking_id)
    )

    lines = [
        f"Hello {booking.user.full_name},",
        "",
        f"Your DjangoAir booking {booking.booking_reference} is confirmed!",
        "",
        "=== TICKETS ===",
    ]

    active_tickets = [t for t in booking.tickets.all() if t.status != TicketStatus.CANCELLED]
    for ticket in active_tickets:
        flight = ticket.flight
        opts = ", ".join(
            f"{to.option.name} (${to.unit_price})" for to in ticket.ticket_options.all()
        ) or "None"
        lines.append(
            f"- Ticket {ticket.ticket_code} | Passenger: {ticket.passenger.full_name} "
            f"| Flight: {flight.flight_number} ({flight.origin.code} -> {flight.destination.code}) "
            f"| Departure: {flight.departure_time.strftime('%Y-%m-%d %H:%M UTC')} "
            f"| Seat: {ticket.seat_number} ({ticket.seat_type.name}) "
            f"| Options: {opts}"
        )

    lines.extend(
        [
            "",
            "=== INVOICE / BILL ===",
            f"Invoice Number: {invoice_number or 'N/A'}",
            f"Subtotal: ${booking.subtotal_amount}",
            f"Discount: -${booking.discount_amount}",
            f"Miles Discount: -${booking.miles_discount_amount}",
            f"Total Paid: ${booking.total_amount}",
            "",
            "=== PERSONAL CABINET ===",
            f"Email: {booking.contact_email}",
        ]
    )

    if password_setup_uid and password_setup_token:
        setup_url = (
            f"{settings.FRONTEND_BASE_URL}/#/set-password"
            f"?uid={password_setup_uid}&token={password_setup_token}"
        )
        lines.append(f"Set Your Password: {setup_url}")
    elif generated_password:
        lines.append(f"Temporary Password: {generated_password}")
    else:
        lines.append("Password: Use your existing Personal Cabinet password.")

    lines.append(
        "Your QR Boarding Pass(es) and itemized Invoice PDF are attached to this email."
    )
    body = "\n".join(lines)
    redacted_preview = body
    if generated_password:
        redacted_preview = redacted_preview.replace(generated_password, "[REDACTED]")
    if password_setup_token:
        redacted_preview = redacted_preview.replace(password_setup_token, "[REDACTED_TOKEN]")
    redacted_preview = redacted_preview[:1000]
    subject = f"DjangoAir Tickets & Bill — Booking {booking.booking_reference}"

    try:
        email_msg = EmailMessage(
            subject=subject,
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[booking.contact_email],
        )
        for ticket in active_tickets:
            pdf_bytes = generate_boarding_pass_pdf(ticket)
            email_msg.attach(
                f"boarding-pass-{ticket.ticket_code}.pdf", pdf_bytes, "application/pdf"
            )
        payment = (
            booking.payments.filter(invoice_number=invoice_number).first()
            or booking.payments.first()
        )
        if payment:
            inv_bytes = generate_invoice_pdf(payment)
            email_msg.attach(
                f"invoice-{payment.invoice_number}.pdf", inv_bytes, "application/pdf"
            )

        email_msg.send(fail_silently=False)
        EmailLog.objects.create(
            recipient=booking.contact_email,
            subject=subject,
            template_type="BOOKING_CONFIRMATION",
            body_preview=redacted_preview,
            status=EmailLog.Status.SENT,
        )
        return {"status": "sent", "recipient": booking.contact_email}
    except (smtplib.SMTPException, OSError, RuntimeError) as exc:
        if _should_retry_smtp(self, exc):
            countdown = min(300, 10 * (2**self.request.retries))
            raise self.retry(exc=exc, countdown=countdown)
        logger.exception("Failed sending booking confirmation email for %s", booking_id)
        EmailLog.objects.create(
            recipient=booking.contact_email,
            subject=subject,
            template_type="BOOKING_CONFIRMATION",
            body_preview=redacted_preview,
            status=EmailLog.Status.FAILED,
            error_message=str(exc),
        )
        return {"status": "failed", "error": str(exc)}


@shared_task(bind=True, max_retries=3, name="notifications.send_password_reset_email")
def send_password_reset_email(self, user_id: str, uid: str, token: str) -> dict:
    """Send a one-time signed password reset link without persisting the raw token in EmailLog."""
    from apps.accounts.models import User

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if not user:
        return {"status": "skipped", "reason": "user_not_found"}

    reset_url = f"{settings.FRONTEND_BASE_URL}/#/set-password?uid={uid}&token={token}"
    subject = "DjangoAir — Reset Your Personal Cabinet Password"
    body = (
        f"Hello {user.full_name},\n\n"
        f"Use the one-time link below to set or reset your DjangoAir password:\n"
        f"{reset_url}\n\n"
        f"If you did not request this, you can safely ignore this email.\n"
    )
    redacted_preview = body.replace(token, "[REDACTED_TOKEN]")[:1000]
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[user.email],
            fail_silently=False,
        )
        EmailLog.objects.create(
            recipient=user.email,
            subject=subject,
            template_type="PASSWORD_RESET",
            body_preview=redacted_preview,
            status=EmailLog.Status.SENT,
        )
        return {"status": "sent", "recipient": user.email}
    except (smtplib.SMTPException, OSError, RuntimeError) as exc:
        if _should_retry_smtp(self, exc):
            countdown = min(300, 10 * (2**self.request.retries))
            raise self.retry(exc=exc, countdown=countdown)
        logger.exception("Failed sending password reset email for user %s", user_id)
        EmailLog.objects.create(
            recipient=user.email,
            subject=subject,
            template_type="PASSWORD_RESET",
            body_preview=redacted_preview,
            status=EmailLog.Status.FAILED,
            error_message=str(exc),
        )
        return {"status": "failed", "error": str(exc)}


@shared_task(bind=True, max_retries=3, name="notifications.send_flight_cancellation_email")
def send_flight_cancellation_email(
    self,
    recipient: str,
    flight_number: str,
    booking_reference: str,
    refund_amount: str,
    refund_destination: str = "cabinet_balance",
    resolution_mode: str = "REFUND",
) -> dict:
    subject = f"DjangoAir Notice — Flight {flight_number} Cancelled"
    if resolution_mode == "PASSENGER_CHOICE":
        action_line = (
            "Your ticket has been marked DISRUPTED. Please sign in to your Personal Cabinet to "
            "choose either complimentary $0.00 same-route rebooking via the AI Disruption Copilot "
            "or a 100% refund of the affected leg."
        )
    elif refund_destination == "stripe":
        action_line = (
            f"An automatic refund of ${refund_amount} has been initiated back to your original "
            "Stripe payment method."
        )
    else:
        action_line = (
            f"An automatic refund of ${refund_amount} has been credited to your Personal Cabinet balance."
        )
    body = (
        f"Hello,\n\n"
        f"We regret to inform you that flight {flight_number} (Booking {booking_reference}) "
        f"has been cancelled by airline operations.\n"
        f"{action_line}\n\n"
        f"DjangoAir Operations"
    )
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient],
            fail_silently=False,
        )
        EmailLog.objects.create(
            recipient=recipient,
            subject=subject,
            template_type="FLIGHT_CANCELLATION",
            body_preview=body[:1000],
            status=EmailLog.Status.SENT,
        )
        return {"status": "sent", "recipient": recipient}
    except (smtplib.SMTPException, OSError, RuntimeError) as exc:
        if _should_retry_smtp(self, exc):
            countdown = min(300, 10 * (2**self.request.retries))
            raise self.retry(exc=exc, countdown=countdown)
        logger.exception("Failed sending flight cancellation email to %s", recipient)
        EmailLog.objects.create(
            recipient=recipient,
            subject=subject,
            template_type="FLIGHT_CANCELLATION",
            body_preview=body[:1000],
            status=EmailLog.Status.FAILED,
            error_message=str(exc),
        )
        return {"status": "failed", "error": str(exc)}


@shared_task(name="notifications.send_departure_reminders")
def send_departure_reminders() -> dict:
    """Celery Beat task sending per-leg exact-once 24h departure reminders for active PAID tickets."""
    from apps.bookings.models import BookingStatus, Ticket, TicketStatus
    from apps.flights.models import FlightStatus

    now = timezone.now()
    window_start = now + timedelta(hours=23)
    window_end = now + timedelta(hours=25)

    upcoming_tickets = (
        Ticket.objects.filter(
            status__in=[TicketStatus.PAID, TicketStatus.CHECKED_IN],
            booking__status__in=[BookingStatus.PAID, BookingStatus.PARTIALLY_CANCELLED],
            flight__status=FlightStatus.SCHEDULED,
            flight__departure_time__gte=window_start,
            flight__departure_time__lte=window_end,
        )
        .select_related("booking", "flight__origin", "flight__destination")
        .order_by("flight__departure_time", "booking_id")
    )

    # Deduplicate to one reminder per (booking_id, flight_id) so round-trip legs each get their own reminder
    legs_to_remind: dict[tuple, tuple] = {}
    for ticket in upcoming_tickets:
        leg_key = (ticket.booking_id, ticket.flight_id)
        if leg_key not in legs_to_remind:
            subject = (
                f"DjangoAir 24h Flight Reminder — {ticket.flight.flight_number} "
                f"(Booking {ticket.booking.booking_reference})"
            )
            legs_to_remind[leg_key] = (ticket.booking, ticket.flight, subject)

    if not legs_to_remind:
        return {"sent": 0, "skipped": 0}

    candidate_subjects = [entry[2] for entry in legs_to_remind.values()]
    already_sent_subjects = set(
        EmailLog.objects.filter(
            template_type="DEPARTURE_REMINDER_24H",
            status=EmailLog.Status.SENT,
            subject__in=candidate_subjects,
        ).values_list("subject", flat=True)
    )

    sent = 0
    skipped = 0
    for booking, flight, subject in legs_to_remind.values():
        if subject in already_sent_subjects:
            skipped += 1
            continue

        body = (
            f"Hello,\n\n"
            f"Reminder: your DjangoAir flight {flight.flight_number} "
            f"({flight.origin.code} -> {flight.destination.code}) departs at "
            f"{flight.departure_time.strftime('%Y-%m-%d %H:%M UTC')} from Gate {flight.gate}.\n"
            f"Booking Reference: {booking.booking_reference}\n"
            f"Complete online check-in in your Personal Cabinet to download your QR boarding pass.\n"
        )
        try:
            send_mail(
                subject=subject,
                message=body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[booking.contact_email],
                fail_silently=False,
            )
            EmailLog.objects.create(
                recipient=booking.contact_email,
                subject=subject,
                template_type="DEPARTURE_REMINDER_24H",
                body_preview=body[:1000],
                status=EmailLog.Status.SENT,
            )
            already_sent_subjects.add(subject)
            sent += 1
        except (smtplib.SMTPException, OSError, RuntimeError) as exc:
            logger.exception(
                "Failed sending 24h reminder for %s (%s)",
                booking.booking_reference,
                flight.flight_number,
            )
            EmailLog.objects.create(
                recipient=booking.contact_email,
                subject=subject,
                template_type="DEPARTURE_REMINDER_24H",
                body_preview=body[:1000],
                status=EmailLog.Status.FAILED,
                error_message=str(exc),
            )

    return {"sent": sent, "skipped": skipped}
