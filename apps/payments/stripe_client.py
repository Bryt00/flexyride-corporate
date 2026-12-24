"""
Stripe Payment Gateway Client for FlexyRide Corporate.
Handles Stripe Checkout Sessions, session verification, and webhook signature verification.
"""

from decimal import Decimal
import logging
from typing import Any

from django.conf import settings
import stripe

logger = logging.getLogger(__name__)


def get_secret_key() -> str:
    return getattr(settings, 'STRIPE_SECRET_KEY', '').strip()


def get_publishable_key() -> str:
    return getattr(settings, 'STRIPE_PUBLISHABLE_KEY', '').strip()


def get_webhook_secret() -> str:
    return getattr(settings, 'STRIPE_WEBHOOK_SECRET', '').strip()


def get_currency() -> str:
    return (getattr(settings, 'STRIPE_CURRENCY', 'GBP') or 'GBP').strip().upper()


def is_configured() -> bool:
    return bool(get_secret_key())


def _as_dict(value: Any) -> dict[str, Any]:
    """Converts a StripeObject or mapping into a plain Python dictionary."""
    if not value:
        return {}
    if isinstance(value, dict):
        return dict(value)
    to_dict = getattr(value, 'to_dict', None)
    if callable(to_dict):
        result = to_dict()
        return dict(result) if isinstance(result, dict) else {}
    return {}


def is_live_keys() -> bool:
    sec = get_secret_key()
    return sec.startswith('sk_live_') or sec.startswith('rk_live_')


def create_checkout_session(
    *,
    amount_in_major: Decimal,
    reference: str,
    product_name: str,
    description: str,
    success_url: str,
    cancel_url: str,
    customer_email: str = '',
    currency: str | None = None,
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Creates a Stripe Checkout Session for a one-time corporate trip payment."""
    secret_key = get_secret_key()
    if not secret_key:
        return {
            'success': False,
            'message': 'Stripe secret key is not configured. Add STRIPE_SECRET_KEY in your .env file.',
        }

    resolved_currency = (currency or get_currency()).strip().lower()
    unit_amount = int((Decimal(str(amount_in_major)) * 100).quantize(Decimal('1')))
    if unit_amount <= 0:
        return {'success': False, 'message': 'Payment amount must be greater than zero.'}

    payload: dict[str, Any] = {
        'mode': 'payment',
        'client_reference_id': reference,
        'success_url': success_url,
        'cancel_url': cancel_url,
        'line_items': [
            {
                'price_data': {
                    'currency': resolved_currency,
                    'unit_amount': unit_amount,
                    'product_data': {
                        'name': product_name[:120],
                        'description': description[:250] if description else 'Corporate charter trip',
                    },
                },
                'quantity': 1,
            }
        ],
        'payment_intent_data': {
            'description': f"{product_name[:100]} ({reference})",
            'metadata': metadata or {},
        },
        'metadata': metadata or {},
    }
    if customer_email:
        payload['customer_email'] = customer_email

    try:
        session = stripe.checkout.Session.create(
            api_key=secret_key,
            idempotency_key=f'checkout-{reference}',
            **payload,
        )
        return {
            'success': True,
            'session_id': session.id,
            'checkout_url': session.url,
            'payment_status': getattr(session, 'payment_status', 'unpaid'),
        }
    except stripe.StripeError as exc:
        logger.warning('Stripe checkout session creation failed for %s: %s', reference, exc)
        return {
            'success': False,
            'message': getattr(exc, 'user_message', None) or str(exc) or 'Unable to initialize Stripe Checkout.',
        }


def retrieve_checkout_session(session_id: str) -> dict[str, Any]:
    """Retrieves a Stripe Checkout Session to verify payment status server-side."""
    secret_key = get_secret_key()
    if not secret_key or not session_id:
        return {'success': False, 'paid': False, 'message': 'Stripe secret key or session ID missing.'}

    try:
        session = stripe.checkout.Session.retrieve(
            session_id,
            expand=['payment_intent'],
            api_key=secret_key,
        )
        payment_intent = getattr(session, 'payment_intent', None)
        if isinstance(payment_intent, dict):
            pi_id = payment_intent.get('id', '')
        else:
            pi_id = getattr(payment_intent, 'id', '') or (payment_intent if isinstance(payment_intent, str) else '')

        payment_status = getattr(session, 'payment_status', '')
        return {
            'success': True,
            'paid': payment_status == 'paid',
            'session_id': session.id,
            'payment_intent_id': pi_id or session.id,
            'payment_status': payment_status,
            'amount_total': getattr(session, 'amount_total', 0),
            'currency': (getattr(session, 'currency', '') or get_currency()).upper(),
            'client_reference_id': getattr(session, 'client_reference_id', '') or '',
            'metadata': _as_dict(getattr(session, 'metadata', None)),
        }
    except stripe.StripeError as exc:
        logger.warning('Stripe session retrieve failed for %s: %s', session_id, exc)
        return {
            'success': False,
            'paid': False,
            'message': getattr(exc, 'user_message', None) or str(exc),
        }


def expire_checkout_session(session_id: str) -> dict[str, Any]:
    """Expires an open Stripe Checkout Session so superseded retries cannot be paid twice."""
    secret_key = get_secret_key()
    if not secret_key or not session_id or not session_id.startswith('cs_'):
        return {'success': False, 'message': 'No active Stripe Checkout Session to expire.'}

    try:
        session = stripe.checkout.Session.expire(session_id, api_key=secret_key)
        return {'success': True, 'session_id': session.id, 'status': getattr(session, 'status', 'expired')}
    except stripe.StripeError as exc:
        logger.info('Stripe session expire skipped/failed for %s: %s', session_id, exc)
        return {'success': False, 'message': getattr(exc, 'user_message', None) or str(exc)}


def create_refund(
    *,
    payment_intent_id: str,
    amount_in_major: Decimal | None = None,
    reason: str = 'requested_by_customer',
    metadata: dict[str, str] | None = None,
    idempotency_key: str = '',
) -> dict[str, Any]:
    """Issues a full or partial Stripe refund against a settled PaymentIntent."""
    secret_key = get_secret_key()
    if not secret_key:
        return {'success': False, 'message': 'Stripe secret key is not configured.'}
    if not payment_intent_id:
        return {'success': False, 'message': 'PaymentIntent ID is required to process a Stripe refund.'}

    params: dict[str, Any] = {
        'payment_intent': payment_intent_id,
        'reason': reason,
        'metadata': metadata or {},
    }
    if amount_in_major is not None:
        unit_amount = int((Decimal(str(amount_in_major)) * 100).quantize(Decimal('1')))
        if unit_amount <= 0:
            return {'success': False, 'message': 'Refund amount must be greater than zero.'}
        params['amount'] = unit_amount

    try:
        kwargs: dict[str, Any] = {'api_key': secret_key, **params}
        if idempotency_key:
            kwargs['idempotency_key'] = idempotency_key
        refund = stripe.Refund.create(**kwargs)
        return {
            'success': True,
            'refund_id': refund.id,
            'status': getattr(refund, 'status', 'succeeded'),
            'amount': getattr(refund, 'amount', 0),
        }
    except stripe.StripeError as exc:
        logger.warning('Stripe refund failed for %s: %s', payment_intent_id, exc)
        return {
            'success': False,
            'message': getattr(exc, 'user_message', None) or str(exc) or 'Unable to issue Stripe refund.',
        }


def construct_webhook_event(payload_bytes: bytes, signature_header: str) -> dict[str, Any]:
    """Verifies the Stripe-Signature header and parses the webhook event."""
    webhook_secret = get_webhook_secret()
    if not webhook_secret:
        raise ValueError('STRIPE_WEBHOOK_SECRET is not configured.')
    if not signature_header:
        raise ValueError('Missing Stripe-Signature header.')

    event = stripe.Webhook.construct_event(
        payload=payload_bytes,
        sig_header=signature_header,
        secret=webhook_secret,
    )
    return _as_dict(event)
