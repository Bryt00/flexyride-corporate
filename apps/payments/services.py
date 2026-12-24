"""Shared payment lifecycle services: failure reinstatement, cancellation policy engine, and refunds."""

from decimal import Decimal, ROUND_HALF_UP
import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from bookings.models import CancellationRequest, TransportationRequest, VehicleAssignment
from feedback.models import BookingTimeline
from notifications.models import Notification
from notifications.webpush import dispatch_notification
from payments import stripe_client
from payments.models import PaymentTransaction
from quotations.models import CustomerQuote

logger = logging.getLogger(__name__)

POLICY_POLICY_DESCRIPTIONS = {
    'FREE_UNPAID': 'No payment settled; free cancellation.',
    'WAIVED_BY_ADMIN': 'Cancellation fee waived by FlexyRide operations (100% refund).',
    'FULL_REFUND_24H_PLUS': 'Cancelled 24+ hours before pickup (100% full refund).',
    'PARTIAL_FEE_2H_TO_24H': 'Cancelled 2-24 hours before pickup or post-dispatch (25% fee, 75% refund).',
    'NON_REFUNDABLE_UNDER_2H': 'Cancelled under 2 hours before pickup or during active trip (non-refundable).',
}


def accept_quote_for_payment(req: TransportationRequest, quote: CustomerQuote) -> None:
    """Marks customer quote accepted and puts booking into AWAITING_CUSTOMER_ACCEPTANCE until paid."""
    quote.status = CustomerQuote.Status.ACCEPTED
    quote.customer_decision_at = timezone.now()
    quote.save(update_fields=['status', 'customer_decision_at', 'updated_at'])

    if req.booking_status != TransportationRequest.BookingStatus.CONFIRMED:
        req.booking_status = TransportationRequest.BookingStatus.AWAITING_CUSTOMER_ACCEPTANCE
        req.save(update_fields=['booking_status', 'updated_at'])


def supersede_pending_payments(req: TransportationRequest, *, actor=None) -> int:
    """Expires any abandoned PENDING Stripe sessions on retry so only one active checkout remains."""
    pending_list = list(
        PaymentTransaction.objects.filter(
            request=req,
            status=PaymentTransaction.Status.PENDING,
        )
    )
    if not pending_list:
        return 0

    for pending in pending_list:
        if pending.gateway_reference and pending.gateway_reference.startswith('cs_'):
            stripe_client.expire_checkout_session(pending.gateway_reference)
        pending.status = PaymentTransaction.Status.FAILED
        pending.save(update_fields=['status'])

    BookingTimeline.objects.create(  # type: ignore
        request=req,
        actor=actor,
        action_type='PAYMENT_RETRY_REINSTATED',
        previous_status=req.booking_status,
        new_status=req.booking_status,
        description=f"Superseded {len(pending_list)} incomplete checkout attempt(s) and opened a fresh payment retry.",
    )
    return len(pending_list)


def mark_payment_failed(
    payment: PaymentTransaction,
    *,
    failure_reason: str = '',
    actor=None,
    gateway_label: str = 'Stripe',
) -> bool:
    """Idempotently records a payment failure, keeps the quote payable, and notifies the customer."""
    clean_reason = (failure_reason or 'Your payment could not be completed.').strip()
    should_notify = False

    with transaction.atomic():
        locked = PaymentTransaction.objects.select_for_update().select_related('request', 'customer_quote').get(pk=payment.pk)
        if locked.status in (PaymentTransaction.Status.SUCCESSFUL, PaymentTransaction.Status.REFUNDED):
            return False

        was_failed = locked.status == PaymentTransaction.Status.FAILED
        locked.status = PaymentTransaction.Status.FAILED
        locked.save(update_fields=['status'])

        req = locked.request
        if req.booking_status == TransportationRequest.BookingStatus.CONFIRMED:
            req.booking_status = TransportationRequest.BookingStatus.QUOTE_AVAILABLE
            req.save(update_fields=['booking_status', 'updated_at'])

        if locked.customer_quote_id and locked.customer_quote.status == CustomerQuote.Status.DECLINED:
            locked.customer_quote.status = CustomerQuote.Status.ACCEPTED
            locked.customer_quote.save(update_fields=['status', 'updated_at'])

        if not was_failed:
            should_notify = True
            BookingTimeline.objects.create(  # type: ignore
                request=req,
                actor=actor,
                action_type='PAYMENT_FAILED',
                previous_status=req.booking_status,
                new_status=req.booking_status,
                description=f"{gateway_label} payment failed for Ref {locked.transaction_reference}: {clean_reason}. Quote reinstated for retry.",
            )

    if should_notify:
        recipient = actor or locked.paid_by or locked.request.requester
        retry_url = f"/requests/{locked.request.request_number}/pay/"
        if recipient:
            dispatch_notification(
                user=recipient,
                request_obj=locked.request,
                title=f"Payment Failed — {locked.request.request_number}",
                message=(
                    f"Payment {locked.currency} {locked.amount:,.2f} failed ({clean_reason}). "
                    f"Your quote remains reserved—click to retry checkout."
                ),
                notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
                url=retry_url,
            )
        from notifications.email_service import send_payment_failed_email
        send_payment_failed_email(locked, failure_reason=clean_reason)

    return should_notify


def evaluate_cancellation_policy(
    req: TransportationRequest,
    paid_amount: Decimal,
    *,
    fee_waived: bool = False,
    now=None,
) -> dict[str, Any]:
    """Calculates cancellation policy tier, fee, and refundable amount based on time to departure."""
    paid = Decimal(str(paid_amount or '0.00')).quantize(Decimal('0.01'))
    if paid <= Decimal('0.00'):
        tier = 'FREE_UNPAID'
        return {
            'tier': tier,
            'policy_applied': POLICY_POLICY_DESCRIPTIONS[tier],
            'cancellation_fee': Decimal('0.00'),
            'refund_amount': Decimal('0.00'),
        }

    if fee_waived:
        tier = 'WAIVED_BY_ADMIN'
        return {
            'tier': tier,
            'policy_applied': POLICY_POLICY_DESCRIPTIONS[tier],
            'cancellation_fee': Decimal('0.00'),
            'refund_amount': paid,
        }

    ref_now = now or timezone.now()
    hours_until_departure = (req.departure_datetime - ref_now).total_seconds() / 3600.0
    dispatched = req.vehicle_assignments.exclude(
        status__in=[VehicleAssignment.Status.CANCELLED, VehicleAssignment.Status.REPLACED]
    ).exists()
    active_trip = req.booking_status in (
        TransportationRequest.BookingStatus.DRIVER_EN_ROUTE,
        TransportationRequest.BookingStatus.DRIVER_ARRIVED,
        TransportationRequest.BookingStatus.PASSENGER_ONBOARD,
        TransportationRequest.BookingStatus.TRIP_IN_PROGRESS,
        TransportationRequest.BookingStatus.COMPLETED,
    )

    if active_trip or hours_until_departure < 2.0:
        tier = 'NON_REFUNDABLE_UNDER_2H'
        fee = paid
        refund = Decimal('0.00')
    elif hours_until_departure < 24.0 or dispatched:
        tier = 'PARTIAL_FEE_2H_TO_24H'
        fee = (paid * Decimal('0.25')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        refund = (paid - fee).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    else:
        tier = 'FULL_REFUND_24H_PLUS'
        fee = Decimal('0.00')
        refund = paid

    return {
        'tier': tier,
        'policy_applied': POLICY_POLICY_DESCRIPTIONS[tier],
        'cancellation_fee': fee,
        'refund_amount': refund,
    }


def _resolve_stripe_payment_intent(payment: PaymentTransaction) -> str:
    ref = (payment.gateway_reference or '').strip()
    if ref.startswith('pi_'):
        return ref
    if ref.startswith('cs_'):
        info = stripe_client.retrieve_checkout_session(ref)
        pi_id = (info.get('payment_intent_id') or '').strip()
        if pi_id.startswith('pi_'):
            return pi_id
    return ''


def process_booking_cancellation(
    req: TransportationRequest,
    *,
    actor,
    reason: str,
    fee_waived: bool = False,
) -> dict[str, Any]:
    """Applies cancellation policy, issues a Stripe refund when eligible, cancels assignments, and emails customer."""
    paid_tx = req.payments.filter(status=PaymentTransaction.Status.SUCCESSFUL).order_by('-payment_date', '-created_at').first()
    paid_amount = paid_tx.amount if paid_tx else Decimal('0.00')
    policy = evaluate_cancellation_policy(req, paid_amount, fee_waived=fee_waived)

    refund_result: dict[str, Any] = {'attempted': False, 'succeeded': False, 'refund_id': '', 'message': ''}
    cancellation_status = CancellationRequest.Status.APPROVED
    processed_at = timezone.now()

    if paid_tx and policy['refund_amount'] > Decimal('0.00'):
        pi_id = _resolve_stripe_payment_intent(paid_tx)
        if pi_id:
            refund_result['attempted'] = True
            res = stripe_client.create_refund(
                payment_intent_id=pi_id,
                amount_in_major=policy['refund_amount'],
                reason='requested_by_customer',
                metadata={
                    'request_number': req.request_number,
                    'payment_reference': paid_tx.transaction_reference,
                    'policy_tier': policy['tier'],
                },
                idempotency_key=f"refund-{paid_tx.transaction_reference}-{req.request_number}",
            )
            refund_result['succeeded'] = bool(res.get('success'))
            refund_result['refund_id'] = res.get('refund_id', '')
            refund_result['message'] = res.get('message', '')
            if res.get('success'):
                paid_tx.status = PaymentTransaction.Status.REFUNDED
                paid_tx.save(update_fields=['status'])
            else:
                cancellation_status = CancellationRequest.Status.PENDING
                processed_at = None
        else:
            # No Stripe PaymentIntent attached (e.g. non-Stripe or manual settlement): queue for finance team
            cancellation_status = CancellationRequest.Status.PENDING
            processed_at = None
            refund_result['message'] = 'Refund queued for finance team review.'

    with transaction.atomic():
        cancellation_req = CancellationRequest.objects.create(
            request=req,
            cancelled_by=actor,
            reason=reason,
            cancellation_fee=policy['cancellation_fee'],
            fee_waived=fee_waived,
            refund_amount=policy['refund_amount'],
            policy_applied=policy['policy_applied'],
            status=cancellation_status,
            processed_at=processed_at,
        )

        previous_booking_status = req.booking_status
        req.cancellation_policy_tier = policy['tier']
        req.booking_status = TransportationRequest.BookingStatus.CANCELLED
        req.save(update_fields=['cancellation_policy_tier', 'booking_status', 'updated_at'])

        req.vehicle_assignments.exclude(
            status__in=[VehicleAssignment.Status.CANCELLED, VehicleAssignment.Status.REPLACED]
        ).update(status=VehicleAssignment.Status.CANCELLED)

        refund_note = (
            f"Refund of {paid_tx.currency} {policy['refund_amount']:,.2f} processed (Stripe {refund_result['refund_id']})."
            if refund_result.get('succeeded') and paid_tx
            else (
                f"Refund of {paid_tx.currency} {policy['refund_amount']:,.2f} pending finance review."
                if paid_tx and policy['refund_amount'] > Decimal('0.00')
                else "No refund applicable."
            )
        )
        BookingTimeline.objects.create(  # type: ignore
            request=req,
            actor=actor,
            action_type='BOOKING_CANCELLED',
            previous_status=previous_booking_status,
            new_status=TransportationRequest.BookingStatus.CANCELLED,
            description=f"Booking cancelled ({policy['tier']}). Fee: {policy['cancellation_fee']:,.2f}. {refund_note}",
        )

    recipient = req.requester or actor
    if recipient:
        dispatch_notification(
            user=recipient,
            request_obj=req,
            title=f"Booking Cancelled — {req.request_number}",
            message=f"{policy['policy_applied']} {refund_note}",
            notification_type=Notification.NotificationType.CANCELLATION,
            url=f"/requests/{req.request_number}/details/",
        )

    from notifications.email_service import send_cancellation_refund_email
    send_cancellation_refund_email(req, cancellation_req, payment_transaction=paid_tx, refund_info=refund_result)

    return {
        'cancellation': cancellation_req,
        'policy': policy,
        'payment': paid_tx,
        'refund': refund_result,
    }


def sync_stripe_refund_webhook(payment_intent_id: str, amount_refunded_minor: int = 0) -> bool:
    """Reconciles charge.refunded / refund.updated webhooks to local PaymentTransaction & CancellationRequest."""
    if not payment_intent_id:
        return False
    payment = PaymentTransaction.objects.filter(gateway_reference=payment_intent_id).select_related('request').first()
    if not payment:
        return False

    already_refunded = payment.status == PaymentTransaction.Status.REFUNDED
    if not already_refunded:
        payment.status = PaymentTransaction.Status.REFUNDED
        payment.save(update_fields=['status'])

    refund_major = (Decimal(amount_refunded_minor) / Decimal('100')).quantize(Decimal('0.01')) if amount_refunded_minor > 0 else payment.amount
    pending_cancel = (
        CancellationRequest.objects.filter(request=payment.request, status=CancellationRequest.Status.PENDING)
        .order_by('-created_at')
        .first()
    )
    if pending_cancel:
        pending_cancel.status = CancellationRequest.Status.APPROVED
        if pending_cancel.refund_amount <= Decimal('0.00'):
            pending_cancel.refund_amount = refund_major
        pending_cancel.processed_at = timezone.now()
        pending_cancel.save(update_fields=['status', 'refund_amount', 'processed_at'])

    if not already_refunded:
        BookingTimeline.objects.create(  # type: ignore
            request=payment.request,
            action_type='STRIPE_REFUND_SYNCED',
            previous_status=payment.request.booking_status,
            new_status=payment.request.booking_status,
            description=f"Stripe refund webhook confirmed {payment.currency} {refund_major:,.2f} refunded for Ref {payment.transaction_reference}.",
        )
        recipient = payment.paid_by or payment.request.requester
        if recipient:
            dispatch_notification(
                user=recipient,
                request_obj=payment.request,
                title=f"Refund Confirmed — {payment.request.request_number}",
                message=f"Your refund of {payment.currency} {refund_major:,.2f} has been confirmed by Stripe.",
                notification_type=Notification.NotificationType.CANCELLATION,
                url=f"/requests/{payment.request.request_number}/details/",
            )
        if not pending_cancel:
            # Dashboard-initiated refund outside portal cancellation UI
            cancel_rec = CancellationRequest.objects.create(
                request=payment.request,
                cancelled_by=recipient or payment.paid_by,
                reason='Refund issued via Stripe Dashboard',
                cancellation_fee=(payment.amount - refund_major).quantize(Decimal('0.01')) if payment.amount > refund_major else Decimal('0.00'),
                refund_amount=refund_major,
                policy_applied='Stripe Refund Confirmed',
                status=CancellationRequest.Status.APPROVED,
                processed_at=timezone.now(),
            )
            from notifications.email_service import send_cancellation_refund_email
            send_cancellation_refund_email(payment.request, cancel_rec, payment_transaction=payment, refund_info={'succeeded': True})

    return True
