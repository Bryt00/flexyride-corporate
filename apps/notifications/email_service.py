"""
Email Service for FlexyRide Corporate.
Dispatches branded transactional emails (Quotes, Confirmations, Receipts, Assignments)
and records notification audit history.
Supports asynchronous execution via Celery background tasks or fallback daemon threads.
"""

import sys
import logging
import threading
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.utils import timezone
from notifications.models import Notification
from notifications.webpush import dispatch_notification

logger = logging.getLogger(__name__)


def should_send_async(explicit_flag=None):
    """
    Determines if email should be sent asynchronously.
    Defaults to synchronous during tests to avoid SQLite test runner locks.
    """
    if explicit_flag is not None:
        return explicit_flag
    if 'test' in sys.argv or 'pytest' in sys.modules or getattr(settings, 'IS_TESTING', False):
        return False
    return getattr(settings, 'EMAIL_ASYNC', True)


def _thread_runner(target_func, args, kwargs):
    from django.db import connection
    connection.close()
    try:
        target_func(*args, **kwargs)
    finally:
        connection.close()


def _dispatch_async(worker_func, worker_args=(), celery_task=None, celery_args=()):
    """
    Asynchronously executes email dispatch.
    Tries Celery first; if Celery task is not available, broker is offline,
    or Celery raises any exception, it immediately executes in a background daemon thread.
    """
    dispatched = False
    if celery_task is not None:
        try:
            celery_task.delay(*celery_args)
            dispatched = True
            logger.info(f"Enqueued email to Celery task: {celery_task.name}")
        except Exception as e:
            logger.warning(f"Celery task dispatch failed or broker offline ({e}); falling back to background daemon thread.")
            dispatched = False

    if not dispatched:
        thread = threading.Thread(target=_thread_runner, args=(worker_func, worker_args, {}), daemon=True)
        thread.start()
        logger.info(f"Dispatched email to background daemon thread: {worker_func.__name__}")


def get_reply_to_email():
    """Returns a list of reply-to email addresses for transactional dispatches."""
    reply_to = getattr(settings, 'REPLY_TO_EMAIL', None)
    if reply_to:
        return [reply_to]
    return [getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')]


# ==============================================================================
# 1. Quote Ready Email
# ==============================================================================

def send_quote_ready_email(customer_quote, request_obj, async_send=None):
    """
    Dispatches official quote ready notification email to corporate client.
    Runs asynchronously in background by default.
    """
    if should_send_async(async_send):
        try:
            from notifications.tasks import send_quote_ready_email_async
            celery_task = send_quote_ready_email_async
            celery_args = (customer_quote.id, request_obj.id)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_quote_ready_email_worker,
            worker_args=(customer_quote, request_obj),
            celery_task=celery_task,
            celery_args=celery_args
        )
        return True
    else:
        return _send_quote_ready_email_worker(customer_quote, request_obj)


def _send_quote_ready_email_worker(customer_quote, request_obj):
    recipient_user = getattr(request_obj, 'requester', None)
    recipient_email = None

    if recipient_user and recipient_user.email:
        recipient_email = recipient_user.email
    elif request_obj.customer and getattr(request_obj.customer, 'contact_email', None):
        recipient_email = request_obj.customer.contact_email
    elif request_obj.customer and getattr(request_obj.customer, 'billing_email', None):
        recipient_email = request_obj.customer.billing_email

    if not recipient_email:
        logger.warning(f"No recipient email found for quote ready on request {request_obj.request_number}")
        return False

    recipient_name = recipient_user.get_full_name() if recipient_user else request_obj.customer.company_name
    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com').rstrip('/')
    auth_url = f"{site_url}/portal/quotes/{request_obj.request_number}/"

    subject = f"Quote Ready: Transfer #{request_obj.request_number} — GHS {customer_quote.final_customer_price:,.2f}"
    context = {
        'request': request_obj,
        'quote': customer_quote,
        'recipient_name': recipient_name,
        'authorization_url': auth_url,
    }

    try:
        html_content = render_to_string('notifications/emails/quote_ready_email.html', context)
        text_content = strip_tags(html_content)

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient_email],
            reply_to=get_reply_to_email(),
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        # Record email notification audit log
        Notification.objects.create(
            recipient=recipient_user,
            request=request_obj,
            channel=Notification.Channel.EMAIL,
            notification_type=Notification.NotificationType.QUOTE_READY,
            title=subject,
            message=f"Dispatched official binding quote of GHS {customer_quote.final_customer_price:,.2f} to {recipient_email}.",
            delivery_status=Notification.DeliveryStatus.SENT,
            sent_at=timezone.now()
        )

        logger.info(f"Quote ready email sent to {recipient_email} for #{request_obj.request_number}")

        # In-app / web push notification
        if recipient_user:
            dispatch_notification(
                user=recipient_user,
                request_obj=request_obj,
                title="Quote Ready for Authorization",
                message=f"Official quote of GHS {customer_quote.final_customer_price:,.0f} ready for #{request_obj.request_number}.",
                notification_type=Notification.NotificationType.QUOTE_READY,
                url=auth_url
            )

        return True

    except Exception as e:
        logger.error(f"Failed to send quote ready email for #{request_obj.request_number}: {e}")
        if recipient_user:
            Notification.objects.create(
                recipient=recipient_user,
                request=request_obj,
                channel=Notification.Channel.EMAIL,
                notification_type=Notification.NotificationType.QUOTE_READY,
                title=subject,
                message=f"Failed dispatching quote email to {recipient_email}: {str(e)}",
                delivery_status=Notification.DeliveryStatus.FAILED
            )
        return False


# ==============================================================================
# 2. Booking Confirmation Email
# ==============================================================================

def send_booking_confirmation_email(request_obj, quote_obj=None, payment_obj=None, async_send=None):
    """
    Dispatches booking confirmation email to corporate client.
    Runs asynchronously in background by default.
    """
    if should_send_async(async_send):
        try:
            from notifications.tasks import send_booking_confirmation_email_async
            celery_task = send_booking_confirmation_email_async
            celery_args = (request_obj.id, quote_obj.id if quote_obj else None, payment_obj.id if payment_obj else None)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_booking_confirmation_email_worker,
            worker_args=(request_obj, quote_obj, payment_obj),
            celery_task=celery_task,
            celery_args=celery_args
        )
        return True
    else:
        return _send_booking_confirmation_email_worker(request_obj, quote_obj, payment_obj)


def _send_booking_confirmation_email_worker(request_obj, quote_obj=None, payment_obj=None):
    recipient_user = getattr(request_obj, 'requester', None)
    recipient_email = None

    if recipient_user and recipient_user.email:
        recipient_email = recipient_user.email
    elif request_obj.customer and getattr(request_obj.customer, 'contact_email', None):
        recipient_email = request_obj.customer.contact_email
    elif request_obj.customer and getattr(request_obj.customer, 'billing_email', None):
        recipient_email = request_obj.customer.billing_email

    if not recipient_email:
        logger.warning(f"No recipient email found for booking confirmation on request {request_obj.request_number}")
        return False

    if not quote_obj:
        quote_obj = request_obj.customer_quotes.exclude(status='DECLINED').order_by('-created_at').first()

    if not payment_obj:
        payment_obj = request_obj.payments.filter(status='SUCCESSFUL').order_by('-created_at').first()

    recipient_name = recipient_user.get_full_name() if recipient_user else request_obj.customer.company_name
    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com').rstrip('/')
    booking_url = f"{site_url}/portal/bookings/{request_obj.request_number}/confirmed/"

    subject = f"Booking Confirmed: Transfer #{request_obj.request_number}"
    context = {
        'request': request_obj,
        'quote': quote_obj,
        'payment': payment_obj,
        'recipient_name': recipient_name,
        'booking_url': booking_url,
        'support_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'dispatch@flexyridegh.com'),
    }

    try:
        html_content = render_to_string('notifications/emails/booking_confirmation_email.html', context)
        text_content = strip_tags(html_content)

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient_email],
            reply_to=get_reply_to_email(),
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        Notification.objects.create(
            recipient=recipient_user,
            request=request_obj,
            channel=Notification.Channel.EMAIL,
            notification_type=Notification.NotificationType.BOOKING_UPDATE,
            title=subject,
            message=f"Booking confirmed email dispatched to {recipient_email} for #{request_obj.request_number}.",
            delivery_status=Notification.DeliveryStatus.SENT,
            sent_at=timezone.now()
        )

        logger.info(f"Booking confirmation email sent to {recipient_email} for #{request_obj.request_number}")

        if recipient_user:
            dispatch_notification(
                user=recipient_user,
                request_obj=request_obj,
                title="Booking Confirmed",
                message=f"Journey #{request_obj.request_number} is confirmed and scheduled.",
                notification_type=Notification.NotificationType.BOOKING_UPDATE,
                url=booking_url
            )

        return True

    except Exception as e:
        logger.error(f"Failed to send booking confirmation email for #{request_obj.request_number}: {e}")
        if recipient_user:
            Notification.objects.create(
                recipient=recipient_user,
                request=request_obj,
                channel=Notification.Channel.EMAIL,
                notification_type=Notification.NotificationType.BOOKING_UPDATE,
                title=subject,
                message=f"Failed sending booking confirmation email to {recipient_email}: {str(e)}",
                delivery_status=Notification.DeliveryStatus.FAILED
            )
        return False


# ==============================================================================
# 3. Payment Receipt Email
# ==============================================================================

def send_payment_receipt_email(payment_transaction, receipt_obj=None, async_send=None):
    """
    Dispatches itemized payment receipt email to corporate client.
    Runs asynchronously in background by default.
    """
    if should_send_async(async_send):
        try:
            from notifications.tasks import send_payment_receipt_email_async
            celery_task = send_payment_receipt_email_async
            celery_args = (payment_transaction.id, receipt_obj.id if receipt_obj else None)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_payment_receipt_email_worker,
            worker_args=(payment_transaction, receipt_obj),
            celery_task=celery_task,
            celery_args=celery_args
        )
        return True
    else:
        return _send_payment_receipt_email_worker(payment_transaction, receipt_obj)


def _send_payment_receipt_email_worker(payment_transaction, receipt_obj=None):
    from payments.models import PaymentReceipt

    req = payment_transaction.request
    recipient_user = getattr(payment_transaction, 'paid_by', None) or getattr(req, 'requester', None)
    recipient_email = None

    if recipient_user and recipient_user.email:
        recipient_email = recipient_user.email
    elif req and req.customer and getattr(req.customer, 'billing_email', None):
        recipient_email = req.customer.billing_email
    elif req and req.customer and getattr(req.customer, 'contact_email', None):
        recipient_email = req.customer.contact_email

    if not recipient_email:
        logger.warning(f"No recipient email found for payment {payment_transaction.transaction_reference}")
        return False

    if not receipt_obj:
        receipt_obj = PaymentReceipt.objects.filter(transaction=payment_transaction).first()

    recipient_name = recipient_user.get_full_name() if recipient_user else (req.customer.company_name if req and req.customer else "Valued Client")
    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com').rstrip('/')
    receipt_url = f"{site_url}/portal/bookings/{req.request_number}/confirmed/" if req else f"{site_url}/portal/invoices/"

    receipt_no = receipt_obj.receipt_number if receipt_obj else payment_transaction.transaction_reference
    subject = f"Payment Receipt #{receipt_no} — {payment_transaction.currency} {payment_transaction.amount:,.2f}"

    context = {
        'payment': payment_transaction,
        'receipt': receipt_obj,
        'request': req,
        'quote': payment_transaction.customer_quote,
        'recipient_name': recipient_name,
        'receipt_url': receipt_url,
        'support_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'corporate@flexyridegh.com'),
    }

    try:
        html_content = render_to_string('notifications/emails/payment_receipt_email.html', context)
        text_content = strip_tags(html_content)

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient_email],
            reply_to=get_reply_to_email(),
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        Notification.objects.create(
            recipient=recipient_user,
            request=req,
            channel=Notification.Channel.EMAIL,
            notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
            title=subject,
            message=f"Official receipt dispatched for {payment_transaction.currency} {payment_transaction.amount:,.2f} to {recipient_email}.",
            delivery_status=Notification.DeliveryStatus.SENT,
            sent_at=timezone.now()
        )

        logger.info(f"Payment receipt email sent to {recipient_email} for ref {payment_transaction.transaction_reference}")

        if recipient_user:
            dispatch_notification(
                user=recipient_user,
                request_obj=req,
                title="Payment Receipt Issued",
                message=f"Receipt #{receipt_no} issued for {payment_transaction.currency} {payment_transaction.amount:,.0f}.",
                notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
                url=receipt_url
            )

        return True

    except Exception as e:
        logger.error(f"Failed to send payment receipt email for {payment_transaction.transaction_reference}: {e}")
        if recipient_user:
            Notification.objects.create(
                recipient=recipient_user,
                request=req,
                channel=Notification.Channel.EMAIL,
                notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
                title=subject,
                message=f"Failed sending payment receipt to {recipient_email}: {str(e)}",
                delivery_status=Notification.DeliveryStatus.FAILED
            )
        return False


# ==============================================================================
# 4. Driver & Vehicle Assigned Email
# ==============================================================================

def send_driver_assigned_email(vehicle_assignment, async_send=None):
    """
    Dispatches driver and vehicle assignment notification email to passenger and requester.
    Runs asynchronously in background by default.
    """
    if should_send_async(async_send):
        try:
            from notifications.tasks import send_driver_assigned_email_async
            celery_task = send_driver_assigned_email_async
            celery_args = (vehicle_assignment.id,)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_driver_assigned_email_worker,
            worker_args=(vehicle_assignment,),
            celery_task=celery_task,
            celery_args=celery_args
        )
        return True
    else:
        return _send_driver_assigned_email_worker(vehicle_assignment)


def _send_driver_assigned_email_worker(vehicle_assignment):
    req = vehicle_assignment.request
    primary_pass = req.passengers.filter(is_primary=True).first() or req.passengers.first()
    requester = getattr(req, 'requester', None)

    # Collect recipient emails without duplicates
    recipient_emails = []
    if primary_pass and primary_pass.email:
        recipient_emails.append(primary_pass.email)
    if requester and requester.email and requester.email not in recipient_emails:
        recipient_emails.append(requester.email)
    if not recipient_emails and req.customer and getattr(req.customer, 'contact_email', None):
        recipient_emails.append(req.customer.contact_email)

    if not recipient_emails:
        logger.warning(f"No recipient email found for driver assignment on request {req.request_number}")
        return False

    recipient_name = primary_pass.full_name if primary_pass else (requester.get_full_name() if requester else "Valued Passenger")
    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com').rstrip('/')
    if primary_pass and primary_pass.tracking_token:
        tracking_url = f"{site_url}/track/{primary_pass.tracking_token}/"
    else:
        tracking_url = f"{site_url}/portal/trips/{req.request_number}/live/"

    driver_name = vehicle_assignment.driver.full_name if vehicle_assignment.driver else "Assigned Chauffeur"
    subject = f"Driver Assigned: Transfer #{req.request_number} — {driver_name}"

    context = {
        'assignment': vehicle_assignment,
        'request': req,
        'primary_passenger': primary_pass,
        'recipient_name': recipient_name,
        'tracking_url': tracking_url,
        'support_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'dispatch@flexyridegh.com'),
    }

    try:
        html_content = render_to_string('notifications/emails/driver_assigned_email.html', context)
        text_content = strip_tags(html_content)

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=recipient_emails,
            reply_to=get_reply_to_email(),
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        Notification.objects.create(
            recipient=requester,
            passenger_info=primary_pass,
            request=req,
            channel=Notification.Channel.EMAIL,
            notification_type=Notification.NotificationType.DRIVER_ASSIGNED,
            title=subject,
            message=f"Chauffeur assignment details ({driver_name}, {vehicle_assignment.vehicle.registration_number}) dispatched to {', '.join(recipient_emails)}.",
            delivery_status=Notification.DeliveryStatus.SENT,
            sent_at=timezone.now()
        )

        logger.info(f"Driver assigned email sent to {recipient_emails} for #{req.request_number}")

        if requester:
            dispatch_notification(
                user=requester,
                request_obj=req,
                title="Driver Assigned",
                message=f"Chauffeur {driver_name} with vehicle {vehicle_assignment.vehicle.registration_number} assigned to #{req.request_number}.",
                notification_type=Notification.NotificationType.DRIVER_ASSIGNED,
                url=tracking_url
            )

        return True

    except Exception as e:
        logger.error(f"Failed to send driver assigned email for #{req.request_number}: {e}")
        if requester:
            Notification.objects.create(
                recipient=requester,
                request=req,
                channel=Notification.Channel.EMAIL,
                notification_type=Notification.NotificationType.DRIVER_ASSIGNED,
                title=subject,
                message=f"Failed sending driver assignment email: {str(e)}",
                delivery_status=Notification.DeliveryStatus.FAILED
            )
        return False


# ==============================================================================
# 5. Provider Welcome & Credentials Email
# ==============================================================================

def send_provider_welcome_email(provider, user, temp_password=None, async_send=None):
    """
    Dispatches onboarding welcome email with login credentials to partner provider administrator.
    Runs asynchronously in background by default.
    """
    provider_id = provider.id if hasattr(provider, 'id') else provider
    user_id = user.id if hasattr(user, 'id') else user

    if should_send_async(async_send):
        try:
            from notifications.tasks import send_provider_welcome_email_async
            celery_task = send_provider_welcome_email_async
            celery_args = (provider_id, user_id, temp_password)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_provider_welcome_email_worker,
            worker_args=(provider, user, temp_password),
            celery_task=celery_task,
            celery_args=celery_args
        )
        return True
    else:
        return _send_provider_welcome_email_worker(provider, user, temp_password)


def _send_provider_welcome_email_worker(provider, user, temp_password=None):
    from accounts.models import ProviderCompany, User as UserModel

    if isinstance(provider, int):
        provider = ProviderCompany.objects.filter(id=provider).first()
    if isinstance(user, int):
        user = UserModel.objects.filter(id=user).first()

    if not provider or not user:
        logger.warning("Provider or User object not found for provider welcome email worker.")
        return False

    recipient_email = user.email or provider.email
    if not recipient_email:
        logger.warning(f"No recipient email found for provider welcome on company {provider.company_name}")
        return False

    recipient_name = user.first_name or provider.contact_person or user.username
    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com')
    if not isinstance(site_url, str) or not site_url.startswith('http'):
        site_url = 'https://flexyridegh.com'
    site_url = site_url.rstrip('/')
    login_url = f"{site_url}/portal/login/"

    subject = f"Welcome to FlexyRide Corporate — Partner Dispatch Portal Access for {provider.company_name}"
    support_email = getattr(settings, 'REPLY_TO_EMAIL', 'operations@flexyridegh.com')

    context = {
        'provider': provider,
        'user': user,
        'temporary_password': temp_password,
        'recipient_name': recipient_name,
        'login_url': login_url,
        'support_email': support_email,
    }

    try:
        html_content = render_to_string('notifications/emails/provider_welcome_email.html', context)
        text_content = strip_tags(html_content)

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
        reply_to = get_reply_to_email()

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient_email],
            reply_to=reply_to,
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        if user and user.pk:
            Notification.objects.create(
                recipient=user,
                channel=Notification.Channel.EMAIL,
                notification_type=Notification.NotificationType.SYSTEM,
                title=subject,
                message=f"Partner dispatch credentials successfully dispatched to {recipient_email}.",
                delivery_status=Notification.DeliveryStatus.SENT,
                sent_at=timezone.now()
            )

        logger.info(f"Provider welcome credentials email sent to {recipient_email} for {provider.company_name}")
        return True

    except Exception as e:
        logger.error(f"Failed to send provider welcome credentials email to {recipient_email}: {e}")
        if user and user.pk:
            try:
                Notification.objects.create(
                    recipient=user,
                    channel=Notification.Channel.EMAIL,
                    notification_type=Notification.NotificationType.SYSTEM,
                    title=subject,
                    message=f"Failed sending provider credentials email: {str(e)}",
                    delivery_status=Notification.DeliveryStatus.FAILED
                )
            except Exception:
                pass
        return False


# ==============================================================================
# 6. RFQ Tender Invitation Email to Providers
# ==============================================================================

def send_rfq_invitation_email(provider, request_obj, async_send=None):
    """
    Dispatches RFQ tender invitation email and in-portal alert to partner transport provider.
    Runs asynchronously in background by default.
    """
    provider_id = provider.id if hasattr(provider, 'id') else provider
    request_id = request_obj.id if hasattr(request_obj, 'id') else request_obj

    if should_send_async(async_send):
        try:
            from notifications.tasks import send_rfq_invitation_email_async
            celery_task = send_rfq_invitation_email_async
            celery_args = (provider_id, request_id)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_rfq_invitation_email_worker,
            worker_args=(provider, request_obj),
            celery_task=celery_task,
            celery_args=celery_args
        )
        return True
    else:
        return _send_rfq_invitation_email_worker(provider, request_obj)


def _send_rfq_invitation_email_worker(provider, request_obj):
    from accounts.models import ProviderCompany, User as UserModel
    from bookings.models import TransportationRequest

    if isinstance(provider, int):
        provider = ProviderCompany.objects.filter(id=provider).first()
    if isinstance(request_obj, int):
        request_obj = TransportationRequest.objects.filter(id=request_obj).first()

    if not provider or not request_obj:
        logger.warning("Provider or TransportationRequest not found for RFQ invitation email worker.")
        return False

    recipient_email = provider.email
    user = UserModel.objects.filter(email=provider.email).first()
    if not recipient_email and user:
        recipient_email = user.email

    if not recipient_email:
        logger.warning(f"No recipient email found for provider RFQ invitation on company {provider.company_name}")
        return False

    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com')
    if not isinstance(site_url, str) or not site_url.startswith('http'):
        site_url = 'https://flexyridegh.com'
    site_url = site_url.rstrip('/')
    quote_url = f"{site_url}/portal/provider/workspace/?tab=rfqs"

    subject = f"New RFQ Tender #{request_obj.request_number} — {request_obj.get_requested_vehicle_category_display()} ({request_obj.pickup_address} → {request_obj.destination_address})"
    support_email = getattr(settings, 'REPLY_TO_EMAIL', 'operations@flexyridegh.com')

    context = {
        'provider': provider,
        'request': request_obj,
        'quote_url': quote_url,
        'support_email': support_email,
    }

    try:
        html_content = render_to_string('notifications/emails/rfq_invitation_email.html', context)
        text_content = strip_tags(html_content)

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
        reply_to = get_reply_to_email()

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient_email],
            reply_to=reply_to,
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        # In-portal notification / web push to provider user if linked
        if user and user.pk:
            try:
                dispatch_notification(
                    user=user,
                    request_obj=request_obj,
                    title=f"New RFQ Tender #{request_obj.request_number}",
                    message=f"New quote tender from {request_obj.customer.company_name} ({request_obj.pickup_address} → {request_obj.destination_address}). 2-hr response window.",
                    notification_type=Notification.NotificationType.BOOKING_UPDATE,
                    url="/portal/provider/workspace/?tab=rfqs"
                )
            except Exception as pe:
                logger.warning(f"Could not dispatch web push / in-app alert for provider RFQ: {pe}")

        logger.info(f"RFQ invitation email sent to {recipient_email} for tender {request_obj.request_number}")
        return True

    except Exception as e:
        logger.error(f"Failed to send RFQ invitation email to {recipient_email}: {e}")
        return False


# ==============================================================================
# 7. Scheduled Ride Reminder Email (2 Hours & 1 Hour Prior to Pickup)
# ==============================================================================

def send_ride_reminder_email(request_obj, reminder_type='2h', async_send=None):
    """
    Dispatches automated pre-trip reminder emails (2 hours or 1 hour prior to pickup)
    to all involved parties: Passenger(s), Corporate Booker/Requester, Chauffeur, and Provider.
    Runs asynchronously in background by default.
    """
    if should_send_async(async_send):
        try:
            from notifications.tasks import send_ride_reminder_email_async
            celery_task = send_ride_reminder_email_async
            celery_args = (request_obj.id, reminder_type)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_ride_reminder_email_worker,
            worker_args=(request_obj, reminder_type),
            celery_task=celery_task,
            celery_args=celery_args
        )
        return True
    else:
        return _send_ride_reminder_email_worker(request_obj, reminder_type)


def _send_ride_reminder_email_worker(request_obj, reminder_type='2h'):
    from bookings.models import TransportationRequest
    if isinstance(request_obj, (int, str)):
        request_obj = TransportationRequest.objects.get(id=request_obj)

    hours_label = "1 hour" if reminder_type == '1h' else "2 hours"
    subject_tag = "Urgent 1-Hour Reminder" if reminder_type == '1h' else "2-Hour Reminder"

    primary_pass = request_obj.passengers.filter(is_primary=True).first() or request_obj.passengers.first()
    assignment = (
        request_obj.vehicle_assignments.filter(status__in=['ASSIGNED', 'EN_ROUTE', 'ARRIVED', 'TRIP_IN_PROGRESS']).first()
        or request_obj.vehicle_assignments.first()
    )

    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com').rstrip('/')
    if primary_pass and primary_pass.tracking_token:
        tracking_url = f"{site_url}/track/{primary_pass.tracking_token}/"
    else:
        tracking_url = f"{site_url}/portal/bookings/{request_obj.request_number}/live/"

    # Assemble parties involved
    parties = []

    # 1. Passengers
    for p in request_obj.passengers.all():
        if p.email and p.email.strip():
            parties.append({
                'email': p.email.strip().lower(),
                'name': p.full_name or "Valued Passenger",
                'role': 'passenger',
                'user': None,
                'passenger': p,
            })

    # 2. Corporate Booker / Requester
    requester = getattr(request_obj, 'requester', None)
    if requester and requester.email and requester.email.strip():
        req_email = requester.email.strip().lower()
        if not any(p['email'] == req_email for p in parties):
            parties.append({
                'email': req_email,
                'name': requester.get_full_name() or requester.username,
                'role': 'passenger',
                'user': requester,
                'passenger': primary_pass,
            })
    elif request_obj.customer and request_obj.customer.contact_email:
        cust_email = request_obj.customer.contact_email.strip().lower()
        if not any(p['email'] == cust_email for p in parties):
            parties.append({
                'email': cust_email,
                'name': request_obj.customer.company_name,
                'role': 'passenger',
                'user': None,
                'passenger': primary_pass,
            })

    # 3. Assigned Chauffeur / Driver
    if assignment and assignment.driver:
        driver = assignment.driver
        driver_user = getattr(driver, 'user', None)
        driver_email = driver_user.email.strip().lower() if (driver_user and driver_user.email) else None
        if driver_email and not any(p['email'] == driver_email for p in parties):
            parties.append({
                'email': driver_email,
                'name': driver.full_name,
                'role': 'driver',
                'user': driver_user,
                'passenger': primary_pass,
            })

    # 4. Assigned Transport Provider / Fleet Supplier
    provider = None
    if assignment and assignment.vehicle and assignment.vehicle.provider:
        provider = assignment.vehicle.provider
    if provider and provider.email and provider.email.strip():
        prov_email = provider.email.strip().lower()
        if not any(p['email'] == prov_email for p in parties):
            parties.append({
                'email': prov_email,
                'name': provider.contact_person or provider.company_name,
                'role': 'provider',
                'user': None,
                'passenger': primary_pass,
            })

    if not parties:
        logger.warning(f"No recipient parties found for ride reminder on request {request_obj.request_number}")
        return False

    from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
    reply_to = get_reply_to_email()
    sent_count = 0

    for party in parties:
        recipient_role = party['role']
        recipient_name = party['name']
        recipient_email = party['email']
        user = party.get('user')
        pass_info = party.get('passenger')

        # Craft role-specific email subject
        if recipient_role == 'driver':
            subject = f"Chauffeur Dispatch Reminder ({subject_tag}): Transfer #{request_obj.request_number} — Pickup in {hours_label}"
        elif recipient_role == 'provider':
            subject = f"Fleet Readiness Reminder ({subject_tag}): Mission #{request_obj.request_number} — Pickup in {hours_label}"
        else:
            subject = f"Scheduled Ride Reminder ({subject_tag}): Transfer #{request_obj.request_number} — Pickup in {hours_label}"

        context = {
            'request': request_obj,
            'assignment': assignment,
            'primary_passenger': primary_pass,
            'recipient_name': recipient_name,
            'recipient_role': recipient_role,
            'reminder_type': reminder_type,
            'hours_label': hours_label,
            'tracking_url': tracking_url,
            'support_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'dispatch@flexyridegh.com'),
        }

        try:
            html_content = render_to_string('notifications/emails/ride_reminder_email.html', context)
            text_content = strip_tags(html_content)

            msg = EmailMultiAlternatives(
                subject=subject,
                body=text_content,
                from_email=from_email,
                to=[recipient_email],
                reply_to=reply_to,
            )
            msg.attach_alternative(html_content, "text/html")
            msg.send(fail_silently=False)

            Notification.objects.create(
                recipient=user,
                passenger_info=pass_info,
                request=request_obj,
                channel=Notification.Channel.EMAIL,
                notification_type=Notification.NotificationType.RIDE_REMINDER,
                title=subject,
                message=f"{hours_label.capitalize()} pre-trip reminder dispatched to {recipient_name} ({recipient_email}). Pickup scheduled at {request_obj.departure_datetime.strftime('%Y-%m-%d %H:%M')}.",
                delivery_status=Notification.DeliveryStatus.DELIVERED,
                sent_at=timezone.now()
            )

            if user and user.pk:
                try:
                    dispatch_notification(
                        user=user,
                        request_obj=request_obj,
                        title=f"Ride Reminder ({hours_label})",
                        message=f"Mission #{request_obj.request_number} departs in {hours_label} at {request_obj.departure_datetime.strftime('%H:%M')}.",
                        notification_type=Notification.NotificationType.RIDE_REMINDER,
                        url=tracking_url
                    )
                except Exception as pe:
                    logger.debug(f"WebPush dispatch optional notice: {pe}")

            sent_count += 1
            logger.info(f"Ride reminder ({reminder_type}) sent to {recipient_email} for #{request_obj.request_number}")

        except Exception as e:
            logger.error(f"Failed to send ride reminder ({reminder_type}) to {recipient_email} for #{request_obj.request_number}: {e}")

    # Record reminder sent milestone on TransportationRequest
    now = timezone.now()
    if reminder_type == '1h':
        request_obj.reminder_1h_sent_at = now
        request_obj.save(update_fields=['reminder_1h_sent_at'])
    else:
        request_obj.reminder_2h_sent_at = now
        request_obj.save(update_fields=['reminder_2h_sent_at'])

    return sent_count > 0


def _resolve_corporate_recipient(request_obj, preferred_user=None):
    """Resolves (recipient_user, recipient_email, recipient_name) for corporate alerts."""
    recipient_user = preferred_user or getattr(request_obj, 'requester', None)
    recipient_email = None
    if recipient_user and getattr(recipient_user, 'email', None):
        recipient_email = recipient_user.email
    elif request_obj and getattr(request_obj, 'customer', None):
        recipient_email = getattr(request_obj.customer, 'billing_email', None) or getattr(request_obj.customer, 'contact_email', None)
    recipient_name = (
        recipient_user.get_full_name() or recipient_user.username
        if recipient_user
        else (request_obj.customer.company_name if request_obj and request_obj.customer else 'Valued Client')
    )
    return recipient_user, recipient_email, recipient_name


def _deliver_transactional_email(
    *,
    recipient_user,
    recipient_email: str,
    request_obj,
    subject: str,
    template_name: str,
    context: dict,
    notification_type: str,
    sent_message: str,
) -> bool:
    """Renders, delivers, and logs an HTML transactional email to Notification."""
    try:
        html_content = render_to_string(template_name, context)
        text_content = strip_tags(html_content)
        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'FlexyRide Operations <operations@flexyridegh.com>')
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient_email],
            reply_to=get_reply_to_email(),
        )
        msg.attach_alternative(html_content, 'text/html')
        msg.send(fail_silently=False)

        Notification.objects.create(
            recipient=recipient_user,
            request=request_obj,
            channel=Notification.Channel.EMAIL,
            notification_type=notification_type,
            title=subject,
            message=sent_message,
            delivery_status=Notification.DeliveryStatus.SENT,
            sent_at=timezone.now(),
        )
        return True
    except Exception as exc:
        logger.error("Failed to send %s to %s: %s", template_name, recipient_email, exc)
        if recipient_user:
            Notification.objects.create(
                recipient=recipient_user,
                request=request_obj,
                channel=Notification.Channel.EMAIL,
                notification_type=notification_type,
                title=subject,
                message=f"Failed sending email to {recipient_email}: {exc}",
                delivery_status=Notification.DeliveryStatus.FAILED,
            )
        return False


# ==============================================================================
# 8. Payment Failure & Retry Reinstatement Email
# ==============================================================================

def send_payment_failed_email(payment_transaction, failure_reason='', async_send=None):
    """Notifies corporate customer when payment fails/expires with a direct checkout retry URL."""
    if should_send_async(async_send):
        try:
            from notifications.tasks import send_payment_failed_email_async
            celery_task = send_payment_failed_email_async
            celery_args = (payment_transaction.id, failure_reason)
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_payment_failed_email_worker,
            worker_args=(payment_transaction, failure_reason),
            celery_task=celery_task,
            celery_args=celery_args,
        )
        return True
    return _send_payment_failed_email_worker(payment_transaction, failure_reason)


def _send_payment_failed_email_worker(payment_transaction, failure_reason=''):
    req = payment_transaction.request
    recipient_user, recipient_email, recipient_name = _resolve_corporate_recipient(
        req, preferred_user=getattr(payment_transaction, 'paid_by', None)
    )
    if not recipient_email:
        logger.warning("No recipient email found for failed payment %s", payment_transaction.transaction_reference)
        return False

    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com').rstrip('/')
    retry_url = f"{site_url}/requests/{req.request_number}/pay/" if req else f"{site_url}/dashboard/"
    subject = f"Action Required: Payment Retry for Booking {req.request_number}"

    return _deliver_transactional_email(
        recipient_user=recipient_user,
        recipient_email=recipient_email,
        request_obj=req,
        subject=subject,
        template_name='notifications/emails/payment_failed_email.html',
        context={
            'payment': payment_transaction,
            'request': req,
            'quote': payment_transaction.customer_quote,
            'recipient_name': recipient_name,
            'failure_reason': failure_reason or 'Your payment was not completed.',
            'retry_url': retry_url,
            'support_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'operations@flexyridegh.com'),
        },
        notification_type=Notification.NotificationType.PAYMENT_CONFIRMED,
        sent_message=f"Payment failure & retry notice dispatched to {recipient_email} for {payment_transaction.transaction_reference}.",
    )


# ==============================================================================
# 9. Cancellation & Refund Confirmation Email
# ==============================================================================

def send_cancellation_refund_email(
    request_obj,
    cancellation_req,
    payment_transaction=None,
    refund_info=None,
    async_send=None,
):
    """Sends booking cancellation breakdown, fee policy tier, and Stripe refund status email."""
    if should_send_async(async_send):
        try:
            from notifications.tasks import send_cancellation_refund_email_async
            celery_task = send_cancellation_refund_email_async
            celery_args = (
                request_obj.id,
                cancellation_req.id,
                payment_transaction.id if payment_transaction else None,
                refund_info or {},
            )
        except Exception:
            celery_task = None
            celery_args = ()

        _dispatch_async(
            worker_func=_send_cancellation_refund_email_worker,
            worker_args=(request_obj, cancellation_req, payment_transaction, refund_info or {}),
            celery_task=celery_task,
            celery_args=celery_args,
        )
        return True
    return _send_cancellation_refund_email_worker(request_obj, cancellation_req, payment_transaction, refund_info or {})


def _send_cancellation_refund_email_worker(request_obj, cancellation_req, payment_transaction=None, refund_info=None):
    recipient_user, recipient_email, recipient_name = _resolve_corporate_recipient(
        request_obj,
        preferred_user=getattr(payment_transaction, 'paid_by', None) or getattr(cancellation_req, 'cancelled_by', None),
    )
    if not recipient_email:
        logger.warning("No recipient email found for cancellation on %s", request_obj.request_number)
        return False

    site_url = getattr(settings, 'SITE_URL', 'https://flexyridegh.com').rstrip('/')
    details_url = f"{site_url}/requests/{request_obj.request_number}/details/"
    currency = getattr(payment_transaction, 'currency', None) or getattr(settings, 'STRIPE_CURRENCY', 'GBP')
    refund_info = refund_info or {}

    if cancellation_req.refund_amount and cancellation_req.refund_amount > 0:
        subject = f"Cancellation & Refund Update — {request_obj.request_number} ({currency} {cancellation_req.refund_amount:,.2f})"
    else:
        subject = f"Booking Cancelled — {request_obj.request_number}"

    return _deliver_transactional_email(
        recipient_user=recipient_user,
        recipient_email=recipient_email,
        request_obj=request_obj,
        subject=subject,
        template_name='notifications/emails/cancellation_refund_email.html',
        context={
            'request': request_obj,
            'cancellation': cancellation_req,
            'payment': payment_transaction,
            'currency': currency,
            'refund_info': refund_info,
            'recipient_name': recipient_name,
            'details_url': details_url,
            'support_email': getattr(settings, 'DEFAULT_FROM_EMAIL', 'operations@flexyridegh.com'),
        },
        notification_type=Notification.NotificationType.CANCELLATION,
        sent_message=(
            f"Cancellation & refund notice sent to {recipient_email} for {request_obj.request_number} "
            f"(refund {currency} {cancellation_req.refund_amount:,.2f}, fee {currency} {cancellation_req.cancellation_fee:,.2f})."
        ),
    )




