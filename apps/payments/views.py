"""Payments, billing statements, and financial gateway views."""
import json
import uuid
from decimal import Decimal
from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse
from django.urls import reverse
from django.contrib.auth.decorators import login_required, user_passes_test
from django.views.decorators.csrf import csrf_exempt
from django.contrib import messages
from django.utils import timezone
from django.db import transaction
from django.db.models import Sum

from bookings.models import TransportationRequest
from payments.models import PaymentTransaction, PaymentReceipt, Invoice
from payments import paystack, stripe_client
from payments.services import (
    mark_payment_failed,
    supersede_pending_payments,
    sync_stripe_refund_webhook,
)
from feedback.models import BookingTimeline
from notifications.models import Notification
from notifications.email_service import send_payment_receipt_email
from notifications.webpush import dispatch_notification
from portal.selectors import _get_customer_company, get_broker_context, get_provider_context
from portal.services import handle_broker_post, handle_provider_post
from portal.views.base import is_corporate, is_broker, is_provider


@login_required
@user_passes_test(is_corporate)
def payment_view(request, request_id='FRC-00000000'):
    """Screen 12: Paystack Gateway Checkout (Mobile Money & Card)."""
    company = _get_customer_company(request.user)
    req = get_object_or_404(TransportationRequest, request_number=request_id, customer=company)
    quote = req.customer_quotes.filter(status__in=['ACCEPTED', 'SENT', 'DRAFT']).order_by('-created_at').first()

    if getattr(settings, 'PAYMENT_MAINTENANCE_MODE', False):
        return render(
            request,
            'payments/payment_maintenance.html',
            {
                'req': req,
                'quote': quote,
                'request_id': request_id,
                'active_tab': 'requests',
                'currency': (
                    stripe_client.get_currency()
                    if getattr(settings, 'PAYMENT_PROVIDER', 'stripe') == 'stripe'
                    else getattr(settings, 'PAYSTACK_CURRENCY', 'GHS')
                ),
                'maintenance_message': getattr(
                    settings,
                    'PAYMENT_MAINTENANCE_MESSAGE',
                    'Online payment checkout is temporarily undergoing scheduled maintenance while we upgrade our payment gateway.',
                ),
            },
            status=503,
        )

    payment_ref = f"PAY-{req.request_number[-8:]}-{uuid.uuid4().hex[:6].upper()}"
    provider = (getattr(settings, 'PAYMENT_PROVIDER', 'stripe') or 'stripe').strip().lower()

    if provider == 'stripe':
        stripe_currency = stripe_client.get_currency()
        if request.method == 'POST' and quote:
            supersede_pending_payments(req, actor=request.user)
            payment = PaymentTransaction.objects.create(
                request=req,
                customer_quote=quote,
                amount=quote.final_customer_price,
                currency=stripe_currency,
                payment_method=PaymentTransaction.PaymentMethod.CARD,
                transaction_reference=payment_ref,
                status=PaymentTransaction.Status.PENDING,
                paid_by=request.user,
            )

            success_url = (
                request.build_absolute_uri(
                    reverse('portal_payment_success', kwargs={'request_id': req.request_number})
                )
                + '?session_id={CHECKOUT_SESSION_ID}'
            )
            cancel_url = (
                request.build_absolute_uri(
                    reverse('portal_payment', kwargs={'request_id': req.request_number})
                )
                + '?cancelled=1'
            )
            provider_id = (
                str(quote.selected_provider_quote.provider_id)
                if quote.selected_provider_quote_id
                else ''
            )

            session_res = stripe_client.create_checkout_session(
                amount_in_major=quote.final_customer_price,
                reference=payment_ref,
                product_name=f"FlexyRide Corporate Trip {req.request_number}",
                description=f"{req.get_journey_type_display()} • {req.pickup_address} -> {req.destination_address}",
                success_url=success_url,
                cancel_url=cancel_url,
                customer_email=request.user.email or company.contact_email,
                currency=stripe_currency,
                metadata={
                    'request_number': req.request_number,
                    'request_id': str(req.id),
                    'quote_id': str(quote.id),
                    'payment_reference': payment_ref,
                    'paid_by_id': str(request.user.id),
                    'provider_id': provider_id,
                    'provider_cost': str(quote.provider_cost),
                    'margin_amount': str(quote.margin_amount),
                },
            )
            if session_res.get('success') and session_res.get('checkout_url'):
                payment.gateway_reference = session_res.get('session_id', '')
                payment.save(update_fields=['gateway_reference'])
                return redirect(session_res['checkout_url'])

            err_msg = session_res.get('message') or 'Unable to start Stripe Checkout. Please try again.'
            mark_payment_failed(payment, failure_reason=err_msg, actor=request.user, gateway_label='Stripe')
            messages.error(request, err_msg)

        last_failed_payment = req.payments.filter(status=PaymentTransaction.Status.FAILED).order_by('-created_at').first()
        return render(request, 'payments/payment.html', {
            'req': req,
            'quote': quote,
            'request_id': request_id,
            'active_tab': 'requests',
            'payment_provider': 'stripe',
            'payment_ref': payment_ref,
            'stripe_configured': stripe_client.is_configured(),
            'stripe_currency': stripe_currency,
            'checkout_cancelled': request.GET.get('cancelled') == '1',
            'last_failed_payment': last_failed_payment,
        })

    paystack_public_key = paystack.get_public_key()
    paystack_currency = paystack.get_currency()
    paystack_amount_subunits = int(quote.final_customer_price * 100) if quote else 0

    paystack_subaccount_code = ''
    paystack_transaction_charge = 0
    if quote:
        if quote.selected_provider_quote and quote.selected_provider_quote.provider.paystack_subaccount_code:
            paystack_subaccount_code = quote.selected_provider_quote.provider.paystack_subaccount_code
        paystack_transaction_charge = int(quote.margin_amount * 100)

    if request.method == 'POST' and quote:
        payment_method = request.POST.get('payment_method', 'MOBILE_MONEY')
        paystack_ref = request.POST.get('paystack_reference') or payment_ref

        verification = paystack.verify_transaction(paystack_ref)

        payment, created = PaymentTransaction.objects.get_or_create(
            transaction_reference=paystack_ref,
            defaults={
                'request': req,
                'customer_quote': quote,
                'amount': quote.final_customer_price,
                'currency': paystack_currency,
                'payment_method': payment_method,
                'gateway_reference': verification.get('gateway_reference', paystack_ref),
                'status': PaymentTransaction.Status.SUCCESSFUL,
                'paid_by': request.user,
                'payment_date': timezone.now()
            }
        )
        if not created:
            payment.status = PaymentTransaction.Status.SUCCESSFUL
            payment.payment_date = timezone.now()
            payment.save()

        PaymentReceipt.objects.get_or_create(transaction=payment)

        req.booking_status = TransportationRequest.BookingStatus.CONFIRMED
        req.save()

        BookingTimeline.objects.create(  # type: ignore
            request=req,
            action_type='STATUS_CHANGE',
            previous_status='QUOTE_AVAILABLE',
            new_status='CONFIRMED',
            actor=request.user,
            description=f"Payment of {payment.currency} {payment.amount:,.2f} verified via Paystack ({payment.get_payment_method_display()})."
        )

        dispatch_notification(
            user=request.user,
            request_obj=req,
            title="Payment Authorized",
            message=f"Your trip {req.request_number} is confirmed. Payment ref: {payment.transaction_reference}.",
            notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
            url=f"/portal/bookings/{req.request_number}/confirmed/"
        )

        messages.success(request, f"Payment of GHS {quote.final_customer_price:,.0f} authorized successfully via Paystack!")
        return redirect('portal_payment_success', request_id=req.request_number)

    return render(request, 'payments/payment.html', {
        'req': req,
        'quote': quote,
        'request_id': request_id,
        'active_tab': 'requests',
        'payment_provider': 'paystack',
        'payment_ref': payment_ref,
        'paystack_public_key': paystack_public_key,
        'paystack_currency': paystack_currency,
        'paystack_amount_subunits': paystack_amount_subunits,
        'paystack_subaccount_code': paystack_subaccount_code,
        'paystack_transaction_charge': paystack_transaction_charge,
    })


def _finalize_successful_payment(
    payment: PaymentTransaction,
    *,
    gateway_reference: str = '',
    actor=None,
    gateway_label: str = 'Stripe',
) -> None:
    """Idempotently marks a payment successful, issues receipt, confirms trip, and notifies customer."""
    with transaction.atomic():
        locked = PaymentTransaction.objects.select_for_update().select_related('request').get(pk=payment.pk)
        was_successful = locked.status == PaymentTransaction.Status.SUCCESSFUL
        if gateway_reference:
            locked.gateway_reference = gateway_reference
        locked.status = PaymentTransaction.Status.SUCCESSFUL
        if not locked.payment_date:
            locked.payment_date = timezone.now()
        locked.save()

        receipt_obj, _ = PaymentReceipt.objects.get_or_create(transaction=locked)

        req = locked.request
        if req.booking_status != TransportationRequest.BookingStatus.CONFIRMED:
            previous_status = req.booking_status
            req.booking_status = TransportationRequest.BookingStatus.CONFIRMED
            req.save()
        else:
            previous_status = req.booking_status

        if not was_successful:
            BookingTimeline.objects.create(  # type: ignore
                request=req,
                action_type='STATUS_CHANGE',
                previous_status=previous_status,
                new_status='CONFIRMED',
                actor=actor,
                description=(
                    f"Payment of {locked.currency} {locked.amount:,.2f} verified via "
                    f"{gateway_label} ({locked.get_payment_method_display()})."
                ),
            )
            recipient = actor or req.requester
            if recipient:
                dispatch_notification(
                    user=recipient,
                    request_obj=req,
                    title="Payment Authorized",
                    message=f"Your trip {req.request_number} is confirmed. Payment ref: {locked.transaction_reference}.",
                    notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
                    url=f"/portal/bookings/{req.request_number}/confirmed/",
                )
            send_payment_receipt_email(locked, receipt_obj)


@login_required
@user_passes_test(is_corporate)
def payment_success_view(request, request_id='FRC-00000000'):
    """Screen 13: Payment Success Receipt — Verifies Stripe Checkout return and shows receipt."""
    company = _get_customer_company(request.user)
    req = get_object_or_404(TransportationRequest, request_number=request_id, customer=company)
    session_id = request.GET.get('session_id', '').strip()

    payment = None
    if session_id:
        payment = req.payments.filter(gateway_reference=session_id).order_by('-created_at').first()
        if not payment:
            payment = req.payments.order_by('-created_at').first()
        if payment and payment.status != PaymentTransaction.Status.SUCCESSFUL:
            session_info = stripe_client.retrieve_checkout_session(session_id)
            if session_info.get('paid'):
                _finalize_successful_payment(
                    payment,
                    gateway_reference=session_info.get('payment_intent_id') or session_id,
                    actor=request.user,
                    gateway_label='Stripe Checkout',
                )
                payment.refresh_from_db()
    else:
        payment = req.payments.order_by('-created_at').first()

    quote = req.customer_quotes.order_by('-created_at').first()

    return render(request, 'payments/payment_success.html', {
        'req': req,
        'payment': payment,
        'quote': quote,
        'request_id': request_id,
        'active_tab': 'requests'
    })


@login_required
@user_passes_test(is_corporate)
def customer_invoices_view(request):
    """Corporate Customer Invoices & Billing Center — Dynamic from DB."""
    company = _get_customer_company(request.user)
    invoices = Invoice.objects.none()
    outstanding_balance = Decimal('0')

    if company:
        invoices = Invoice.objects.filter(customer=company).order_by('-created_at')
        outstanding_balance = invoices.filter(
            status__in=['SENT', 'OVERDUE']
        ).aggregate(total=Sum('total'))['total'] or Decimal('0')

    return render(request, 'payments/customer_invoices.html', {
        'active_tab': 'invoices',
        'role_title': 'Corporate Customer',
        'company': company,
        'invoices': invoices,
        'outstanding_balance': outstanding_balance,
    })


@login_required
def receipt_printable_view(request, receipt_ref):
    """Print-ready official VAT tax receipt view (US-23, US-106)."""
    payment = get_object_or_404(
        PaymentTransaction.objects.select_related('request', 'request__customer'),
        transaction_reference=receipt_ref
    )
    req = payment.request
    return render(request, 'payments/receipt_printable.html', {
        'payment': payment,
        'req': req,
        'company': req.customer,
        'user': request.user
    })


@login_required
def invoice_printable_view(request, invoice_num):
    """Print-ready corporate billing statement and invoice view."""
    invoice = get_object_or_404(
        Invoice.objects.select_related('customer').prefetch_related('line_items__request'),
        invoice_number=invoice_num
    )
    return render(request, 'payments/invoice_printable.html', {
        'invoice': invoice,
        'customer': invoice.customer,
        'line_items': invoice.line_items.all()
    })


@csrf_exempt
def paystack_webhook_view(request):
    """Paystack Webhook Receiver with HMAC-SHA512 Verification (US-21, US-105)."""
    if request.method != 'POST':
        return HttpResponse("Method not allowed", status=405)

    signature = request.META.get('HTTP_X_PAYSTACK_SIGNATURE', '')
    payload = request.body

    if not paystack.verify_webhook_signature(payload, signature):
        return HttpResponse("Invalid signature", status=400)

    try:
        event = json.loads(payload.decode('utf-8'))
    except Exception:
        return HttpResponse("Malformed JSON", status=400)

    event_type = event.get('event')
    data = event.get('data', {})

    if event_type == 'charge.success':
        ref = data.get('reference')
        payment = PaymentTransaction.objects.filter(transaction_reference=ref).first()
        if payment:
            payment.status = PaymentTransaction.Status.SUCCESSFUL
            payment.gateway_reference = data.get('id', ref)
            payment.payment_date = timezone.now()
            payment.save()

            req = payment.request
            req.booking_status = TransportationRequest.BookingStatus.CONFIRMED
            req.save()

            BookingTimeline.objects.create(
                request=req,
                action_type='STATUS_CHANGE',
                previous_status='QUOTE_AVAILABLE',
                new_status='CONFIRMED',
                description=f"Payment verified via Paystack Webhook: Ref {ref}"
            )

            if req.requester:
                dispatch_notification(
                    user=req.requester,
                    request_obj=req,
                    title="Payment Received",
                    message=f"Payment for journey {req.request_number} confirmed via Paystack webhook.",
                    notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
                    url=f"/portal/bookings/{req.request_number}/confirmed/"
                )

    return HttpResponse("Webhook received", status=200)


@csrf_exempt
def stripe_webhook_view(request):
    """Stripe Webhook Receiver with Stripe-Signature verification."""
    if request.method != 'POST':
        return HttpResponse("Method not allowed", status=405)

    signature = request.META.get('HTTP_STRIPE_SIGNATURE', '')
    try:
        event = stripe_client.construct_webhook_event(request.body, signature)
    except Exception:
        return HttpResponse("Invalid webhook signature", status=400)

    event_type = event.get('type', '')
    obj = (event.get('data') or {}).get('object') or {}

    if event_type == 'checkout.session.completed' and obj.get('payment_status') == 'paid':
        session_id = obj.get('id', '')
        ref = obj.get('client_reference_id') or (obj.get('metadata') or {}).get('payment_reference', '')
        payment = (
            PaymentTransaction.objects.filter(gateway_reference=session_id).first()
            or (PaymentTransaction.objects.filter(transaction_reference=ref).first() if ref else None)
        )
        if payment:
            gateway_ref = obj.get('payment_intent') or session_id
            _finalize_successful_payment(
                payment,
                gateway_reference=str(gateway_ref),
                gateway_label='Stripe Webhook',
            )
    elif event_type in ('checkout.session.expired', 'checkout.session.async_payment_failed'):
        session_id = obj.get('id', '')
        ref = obj.get('client_reference_id') or (obj.get('metadata') or {}).get('payment_reference', '')
        payment = (
            (PaymentTransaction.objects.filter(gateway_reference=session_id).first() if session_id else None)
            or (PaymentTransaction.objects.filter(transaction_reference=ref).first() if ref else None)
        )
        if payment:
            reason = (
                'Stripe Checkout session expired before payment completed.'
                if event_type == 'checkout.session.expired'
                else 'Asynchronous Stripe payment failed to clear.'
            )
            mark_payment_failed(payment, failure_reason=reason, gateway_label='Stripe Webhook')
    elif event_type == 'payment_intent.payment_failed':
        pi_id = obj.get('id', '')
        meta = obj.get('metadata') or {}
        ref = meta.get('payment_reference', '')
        payment = (
            (PaymentTransaction.objects.filter(gateway_reference=pi_id).first() if pi_id else None)
            or (PaymentTransaction.objects.filter(transaction_reference=ref).first() if ref else None)
        )
        if payment:
            err_info = obj.get('last_payment_error') or {}
            reason = err_info.get('message') or err_info.get('code') or 'Card authorization was declined.'
            mark_payment_failed(payment, failure_reason=str(reason), gateway_label='Stripe Webhook')
    elif event_type == 'charge.refunded':
        pi_id = obj.get('payment_intent') or ''
        amount_refunded = int(obj.get('amount_refunded') or 0)
        sync_stripe_refund_webhook(str(pi_id), amount_refunded)

    return HttpResponse("Webhook received", status=200)


@login_required
@user_passes_test(is_broker)
def broker_financials_view(request):
    """Broker Commission Margins, Settlement Reconciliation & GRA E-VAT Ledger."""
    if request.method == 'POST':
        return handle_broker_post(request)
    context = get_broker_context(request)
    context['active_tab'] = 'broker_financials'
    return render(request, 'payments/broker_financials.html', context)


@login_required
@user_passes_test(is_provider)
def provider_payouts_view(request):
    """Earnings & Payouts Page for Transport Suppliers."""
    if request.method == 'POST':
        return handle_provider_post(request)
    ctx = get_provider_context(request)
    ctx['active_tab'] = 'provider_payouts'
    return render(request, 'payments/provider_payouts.html', ctx)


@login_required
def paystack_banks_api(request):
    """Returns settlement banks or mobile money networks supported by Paystack."""
    bank_type = request.GET.get('type', 'ghipss').strip().lower()
    res = paystack.list_banks(bank_type=bank_type)
    return HttpResponse(json.dumps(res), content_type='application/json')


@login_required
def paystack_resolve_account_api(request):
    """Resolves and verifies an account / MoMo number with Paystack."""
    account_number = request.GET.get('account_number', '').strip()
    bank_code = request.GET.get('bank_code', '').strip()
    if not account_number or not bank_code:
        return HttpResponse(
            json.dumps({"success": False, "message": "Account number and bank code are required."}),
            content_type='application/json',
            status=400
        )
    res = paystack.resolve_account_number(account_number=account_number, bank_code=bank_code)
    return HttpResponse(json.dumps(res), content_type='application/json')
