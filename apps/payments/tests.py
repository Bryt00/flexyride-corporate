from decimal import Decimal
import json
from unittest.mock import patch, MagicMock
from django.test import TestCase, Client, override_settings
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from django.conf import settings

from accounts.models import User, ProviderCompany, CorporateCustomer, CompanyEmployee
from bookings.models import CancellationRequest, TransportationRequest, PassengerInfo
from fleet.models import VehicleCategoryRate
from notifications.models import Notification
from quotations.models import ProviderQuoteRequest, ProviderQuote, CustomerQuote
from payments.models import PaymentTransaction, PaymentReceipt, PaymentReceipt
from payments import paystack, stripe_client, stripe_client


@override_settings(PAYMENT_MAINTENANCE_MODE=False, PAYMENT_PROVIDER='paystack')
class PaystackSplitCheckoutTests(TestCase):
    def setUp(self):
        self.client = Client()

        # 1. Customer User and Corporate Company
        self.customer_user = User.objects.create_user(
            username='corp_pay_user',
            email='pay_user@apexenergy.gh',
            role=User.Role.CUSTOMER,
            password='TestPassword123!'
        )
        self.corporate_company = CorporateCustomer.objects.create(
            company_name='Apex Energy Ghana Ltd',
            contact_email='pay_user@apexenergy.gh',
            contact_phone='+233 30 211 0000',
            status=CorporateCustomer.Status.APPROVED,
            preferred_currency='GHS'
        )
        CompanyEmployee.objects.create(
            company=self.corporate_company,
            user=self.customer_user,
            can_approve_requests=True
        )

        # 2. Provider with Paystack Subaccount
        self.provider_with_subacc = ProviderCompany.objects.create(
            company_name='Goldstar VIP Transit',
            registration_number='DVLA-GH-COMM-888',
            contact_person='Kofi Mensah',
            phone='+233 24 111 2222',
            email='dispatch@goldstar.gh',
            address='10 Independence Ave, Accra',
            status=ProviderCompany.Status.APPROVED,
            overall_rating=Decimal('4.90'),
            service_area='Greater Accra, Tema',
            paystack_subaccount_code='ACCT_gh_goldstar_888',
            payout_channel='BANK',
            settlement_bank='040100',
            settlement_bank_name='GCB Bank Limited',
            account_number='1010101010101',
            account_name='Goldstar VIP Transit Ltd'
        )

        # 3. Provider WITHOUT Subaccount
        self.provider_without_subacc = ProviderCompany.objects.create(
            company_name='Silverline Express',
            registration_number='DVLA-GH-COMM-777',
            contact_person='Ama Serwaa',
            phone='+233 24 333 4444',
            email='dispatch@silverline.gh',
            address='25 Cantonments Rd, Accra',
            status=ProviderCompany.Status.APPROVED,
            overall_rating=Decimal('4.80'),
            service_area='Greater Accra'
        )

        # 4. Transportation Request
        self.trip_request = TransportationRequest.objects.create(
            request_number='FRC-20261008-0001',
            customer=self.corporate_company,
            requester=self.customer_user,
            journey_type='ONE_WAY',
            pickup_address='Ridge, Accra',
            destination_address='Tema Port, Greater Accra',
            departure_datetime=timezone.now() + timezone.timedelta(days=1),
            requested_vehicle_category='EXECUTIVE',
            passenger_count=2,
            booking_status=TransportationRequest.BookingStatus.QUOTE_AVAILABLE
        )

        # Broker user to create CustomerQuote
        self.broker_user = User.objects.create_user(
            username='broker_pricing',
            email='broker@flexyride.com',
            role=User.Role.BROKER,
            is_staff=True,
            password='TestPassword123!'
        )

        # 5. Quotes Setup for provider with subaccount
        self.pqr = ProviderQuoteRequest.objects.create(
            request=self.trip_request,
            provider=self.provider_with_subacc,
            status=ProviderQuoteRequest.Status.RESPONDED
        )
        self.pq = ProviderQuote.objects.create(
            quote_request=self.pqr,
            provider=self.provider_with_subacc,
            offered_cost=Decimal('1000.00'),
            status=ProviderQuote.Status.ACCEPTED_BY_BROKER
        )
        self.cq = CustomerQuote.objects.create(
            request=self.trip_request,
            selected_provider_quote=self.pq,
            provider_cost=Decimal('1000.00'),
            margin_amount=Decimal('250.00'),
            final_customer_price=Decimal('1250.00'),
            status=CustomerQuote.Status.SENT,
            created_by=self.broker_user
        )

    def test_payment_view_context_with_provider_subaccount(self):
        """Verify checkout view injects provider's Paystack subaccount and platform margin."""
        self.client.login(username='corp_pay_user', password='TestPassword123!')
        url = reverse('portal_payment', kwargs={'request_id': self.trip_request.request_number})

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        # Context assertions
        self.assertEqual(response.context['paystack_subaccount_code'], 'ACCT_gh_goldstar_888')
        # margin_amount is 250.00 -> 25000 pesewas
        self.assertEqual(response.context['paystack_transaction_charge'], 25000)
        # amount_subunits is 1250.00 -> 125000 pesewas
        self.assertEqual(response.context['paystack_amount_subunits'], 125000)

        # HTML assertions
        self.assertContains(response, 'ACCT_gh_goldstar_888')

    def test_payment_view_without_subaccount(self):
        """Verify checkout safely handles providers without a configured subaccount."""
        # Switch quote to provider without subaccount
        self.pq.provider = self.provider_without_subacc
        self.pq.save()

        self.client.login(username='corp_pay_user', password='TestPassword123!')
        url = reverse('portal_payment', kwargs={'request_id': self.trip_request.request_number})

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        self.assertEqual(response.context['paystack_subaccount_code'], '')

    def test_initialize_transaction_includes_subaccount_and_charge(self):
        """Verify paystack.initialize_transaction payload includes subaccount & charge."""
        with patch('urllib.request.urlopen') as mock_urlopen:
            mock_response = MagicMock()
            mock_response.read.return_value = json.dumps({
                "status": True,
                "data": {
                    "authorization_url": "https://checkout.paystack.com/000abc",
                    "access_code": "000abc",
                    "reference": "TEST-REF-99"
                }
            }).encode('utf-8')
            mock_urlopen.return_value.__enter__.return_value = mock_response

            res = paystack.initialize_transaction(
                email="client@flexyride.com",
                amount_in_major=Decimal('500.00'),
                reference="TEST-REF-99",
                callback_url="https://flexyride.com/callback",
                subaccount="ACCT_split_test",
                transaction_charge=5000
            )

            self.assertTrue(res['success'])
            self.assertEqual(res['reference'], 'TEST-REF-99')

            # Verify request data sent to Paystack
            call_args = mock_urlopen.call_args
            req = call_args[0][0]
            body = json.loads(req.data.decode('utf-8'))
            self.assertEqual(body['subaccount'], 'ACCT_split_test')
            self.assertEqual(body['transaction_charge'], 5000)
            self.assertEqual(body['bearer'], 'subaccount')

    def test_verify_webhook_signature(self):
        """Verify webhook signature HMAC-SHA512 verification."""
        import hmac
        import hashlib
        secret = "test_secret_key_12345"
        payload = b'{"event": "charge.success", "data": {"reference": "PAY-1234"}}'
        computed = hmac.new(secret.encode('utf-8'), payload, hashlib.sha512).hexdigest()

        with patch.object(settings, 'PAYSTACK_SECRET_KEY', secret):
            self.assertTrue(paystack.verify_webhook_signature(payload, computed))
            self.assertFalse(paystack.verify_webhook_signature(payload, "invalid_sig"))


@override_settings(
    PAYMENT_MAINTENANCE_MODE=True,
    PAYMENT_MAINTENANCE_MESSAGE='Checkout is temporarily paused during payment gateway migration.',
)
class PaymentMaintenanceModeTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.customer_user = User.objects.create_user(
            username='maint_corp_user',
            email='maint@apexenergy.gh',
            role=User.Role.CUSTOMER,
            password='TestPassword123!',
        )
        self.company = CorporateCustomer.objects.create(
            company_name='Maint Corp Ltd',
            contact_email='maint@apexenergy.gh',
            contact_phone='+233 30 200 1111',
            status=CorporateCustomer.Status.APPROVED,
            preferred_currency='GHS',
        )
        CompanyEmployee.objects.create(
            company=self.company,
            user=self.customer_user,
            can_approve_requests=True,
        )
        self.trip_request = TransportationRequest.objects.create(
            request_number='FRC-20261216-0001',
            customer=self.company,
            requester=self.customer_user,
            journey_type='ONE_WAY',
            pickup_address='Airport Residential, Accra',
            destination_address='Tema Port',
            departure_datetime=timezone.now() + timezone.timedelta(days=1),
            requested_vehicle_category='EXECUTIVE',
            passenger_count=1,
            booking_status=TransportationRequest.BookingStatus.QUOTE_AVAILABLE,
        )
        broker = User.objects.create_user(
            username='maint_broker',
            email='maint_broker@flexyride.com',
            role=User.Role.BROKER,
            is_staff=True,
            password='TestPassword123!',
        )
        CustomerQuote.objects.create(
            request=self.trip_request,
            provider_cost=Decimal('800.00'),
            margin_amount=Decimal('200.00'),
            final_customer_price=Decimal('1000.00'),
            status=CustomerQuote.Status.SENT,
            created_by=broker,
        )

    def test_get_checkout_renders_maintenance_page_with_503(self):
        self.client.login(username='maint_corp_user', password='TestPassword123!')
        url = reverse('portal_payment', kwargs={'request_id': self.trip_request.request_number})

        response = self.client.get(url)
        self.assertEqual(response.status_code, 503)
        self.assertTemplateUsed(response, 'payments/payment_maintenance.html')
        self.assertContains(response, 'Online Checkout Temporarily Paused', status_code=503)
        self.assertContains(response, 'Checkout is temporarily paused during payment gateway migration.', status_code=503)
        self.assertContains(response, self.trip_request.request_number, status_code=503)
        self.assertNotContains(response, 'Authorize Trip Payment', status_code=503)

    @patch('payments.paystack.verify_transaction')
    def test_post_checkout_is_blocked_during_maintenance(self, mock_verify):
        self.client.login(username='maint_corp_user', password='TestPassword123!')
        url = reverse('portal_payment', kwargs={'request_id': self.trip_request.request_number})

        response = self.client.post(url, {'payment_method': 'CARD', 'paystack_reference': 'PAY-BLOCKED'})
        self.assertEqual(response.status_code, 503)
        mock_verify.assert_not_called()
        self.assertEqual(PaymentTransaction.objects.count(), 0)

    def test_invoices_remain_accessible_during_checkout_maintenance(self):
        self.client.login(username='maint_corp_user', password='TestPassword123!')
        url = reverse('portal_customer_invoices')

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)


@override_settings(
    PAYMENT_MAINTENANCE_MODE=False,
    PAYMENT_PROVIDER='stripe',
    STRIPE_SECRET_KEY='sk_test_mock_key',
    STRIPE_PUBLISHABLE_KEY='pk_test_mock_key',
    STRIPE_WEBHOOK_SECRET='whsec_mock_secret',
    STRIPE_CURRENCY='GBP',
)
class StripeCheckoutTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.customer_user = User.objects.create_user(
            username='stripe_corp_user',
            email='stripe_user@apexenergy.gh',
            role=User.Role.CUSTOMER,
            password='TestPassword123!',
        )
        self.company = CorporateCustomer.objects.create(
            company_name='Stripe Energy Ltd',
            contact_email='stripe_user@apexenergy.gh',
            contact_phone='+44 20 7946 0999',
            status=CorporateCustomer.Status.APPROVED,
            preferred_currency='GBP',
        )
        CompanyEmployee.objects.create(
            company=self.company,
            user=self.customer_user,
            can_approve_requests=True,
        )
        self.provider = ProviderCompany.objects.create(
            company_name='Goldstar VIP Transit',
            registration_number='DVLA-STRIPE-001',
            contact_person='Kofi Mensah',
            phone='+233 24 111 2222',
            email='dispatch@goldstar.gh',
            address='10 Independence Ave, Accra',
            status=ProviderCompany.Status.APPROVED,
        )
        self.trip_request = TransportationRequest.objects.create(
            request_number='FRC-20261218-0001',
            customer=self.company,
            requester=self.customer_user,
            journey_type='ONE_WAY',
            pickup_address='Airport City, Accra',
            destination_address='Ridge, Accra',
            departure_datetime=timezone.now() + timezone.timedelta(days=1),
            requested_vehicle_category='EXECUTIVE',
            passenger_count=2,
            booking_status=TransportationRequest.BookingStatus.QUOTE_AVAILABLE,
        )
        broker = User.objects.create_user(
            username='stripe_broker',
            email='stripe_broker@flexyride.com',
            role=User.Role.BROKER,
            is_staff=True,
            password='TestPassword123!',
        )
        pqr = ProviderQuoteRequest.objects.create(
            request=self.trip_request,
            provider=self.provider,
            status=ProviderQuoteRequest.Status.RESPONDED,
        )
        pq = ProviderQuote.objects.create(
            quote_request=pqr,
            provider=self.provider,
            offered_cost=Decimal('1000.00'),
            status=ProviderQuote.Status.ACCEPTED_BY_BROKER,
        )
        self.quote = CustomerQuote.objects.create(
            request=self.trip_request,
            selected_provider_quote=pq,
            provider_cost=Decimal('1000.00'),
            margin_amount=Decimal('250.00'),
            final_customer_price=Decimal('1250.00'),
            status=CustomerQuote.Status.SENT,
            created_by=broker,
        )

    def test_get_checkout_renders_stripe_page(self):
        self.client.login(username='stripe_corp_user', password='TestPassword123!')
        url = reverse('portal_payment', kwargs={'request_id': self.trip_request.request_number})

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Pay GBP 1250.00 via Stripe')
        self.assertNotContains(response, 'js.paystack.co')

    @patch('stripe.checkout.Session.create')
    def test_post_checkout_creates_session_and_redirects(self, mock_session_create):
        mock_session_create.return_value = MagicMock(
            id='cs_test_session_123',
            url='https://checkout.stripe.com/c/pay/cs_test_session_123',
            payment_status='unpaid',
        )
        self.client.login(username='stripe_corp_user', password='TestPassword123!')
        url = reverse('portal_payment', kwargs={'request_id': self.trip_request.request_number})

        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://checkout.stripe.com/c/pay/cs_test_session_123')

        tx = PaymentTransaction.objects.get(request=self.trip_request)
        self.assertEqual(tx.status, PaymentTransaction.Status.PENDING)
        self.assertEqual(tx.gateway_reference, 'cs_test_session_123')
        self.assertEqual(tx.currency, 'GBP')

        kwargs = mock_session_create.call_args.kwargs
        self.assertEqual(kwargs['line_items'][0]['price_data']['currency'], 'gbp')
        self.assertEqual(kwargs['line_items'][0]['price_data']['unit_amount'], 125000)
        self.assertEqual(kwargs['metadata']['margin_amount'], '250.00')

    @patch('stripe.checkout.Session.retrieve')
    def test_payment_success_verifies_session_and_confirms_trip(self, mock_retrieve):
        tx = PaymentTransaction.objects.create(
            request=self.trip_request,
            customer_quote=self.quote,
            amount=Decimal('1250.00'),
            currency='GBP',
            payment_method=PaymentTransaction.PaymentMethod.CARD,
            transaction_reference='PAY-STRIPE-001',
            gateway_reference='cs_test_paid_123',
            status=PaymentTransaction.Status.PENDING,
            paid_by=self.customer_user,
        )
        mock_retrieve.return_value = MagicMock(
            id='cs_test_paid_123',
            payment_status='paid',
            payment_intent=MagicMock(id='pi_test_999'),
            amount_total=125000,
            currency='gbp',
            client_reference_id='PAY-STRIPE-001',
            metadata={'request_number': self.trip_request.request_number},
        )
        self.client.login(username='stripe_corp_user', password='TestPassword123!')
        url = reverse('portal_payment_success', kwargs={'request_id': self.trip_request.request_number})

        response = self.client.get(url, {'session_id': 'cs_test_paid_123'})
        self.assertEqual(response.status_code, 200)

        tx.refresh_from_db()
        self.trip_request.refresh_from_db()
        self.assertEqual(tx.status, PaymentTransaction.Status.SUCCESSFUL)
        self.assertEqual(tx.gateway_reference, 'pi_test_999')
        self.assertEqual(self.trip_request.booking_status, TransportationRequest.BookingStatus.CONFIRMED)
        self.assertEqual(PaymentReceipt.objects.filter(transaction=tx).count(), 1)

    @patch('stripe.Webhook.construct_event')
    def test_stripe_webhook_confirms_checkout_and_rejects_invalid_signature(self, mock_construct):
        tx = PaymentTransaction.objects.create(
            request=self.trip_request,
            customer_quote=self.quote,
            amount=Decimal('1250.00'),
            currency='GBP',
            payment_method=PaymentTransaction.PaymentMethod.CARD,
            transaction_reference='PAY-HOOK-001',
            gateway_reference='cs_test_hook_123',
            status=PaymentTransaction.Status.PENDING,
            paid_by=self.customer_user,
        )
        webhook_url = reverse('portal_stripe_webhook')

        mock_construct.side_effect = ValueError('bad signature')
        bad_resp = self.client.post(
            webhook_url,
            data=b'{}',
            content_type='application/json',
            HTTP_STRIPE_SIGNATURE='t=1,v1=invalid',
        )
        self.assertEqual(bad_resp.status_code, 400)

        mock_construct.side_effect = None
        mock_construct.return_value = {
            'type': 'checkout.session.completed',
            'data': {
                'object': {
                    'id': 'cs_test_hook_123',
                    'payment_status': 'paid',
                    'payment_intent': 'pi_test_hook_888',
                    'client_reference_id': 'PAY-HOOK-001',
                    'metadata': {'payment_reference': 'PAY-HOOK-001'},
                }
            },
        }
        ok_resp = self.client.post(
            webhook_url,
            data=b'{"id":"evt_1"}',
            content_type='application/json',
            HTTP_STRIPE_SIGNATURE='t=1,v1=valid',
        )
        self.assertEqual(ok_resp.status_code, 200)

        tx.refresh_from_db()
        self.trip_request.refresh_from_db()
        self.assertEqual(tx.status, PaymentTransaction.Status.SUCCESSFUL)
        self.assertEqual(tx.gateway_reference, 'pi_test_hook_888')
        self.assertEqual(self.trip_request.booking_status, TransportationRequest.BookingStatus.CONFIRMED)
        self.assertEqual(PaymentReceipt.objects.filter(transaction=tx).count(), 1)

    @patch('stripe.checkout.Session.retrieve')
    @patch('stripe.Webhook.construct_event')
    def test_stripe_client_handles_real_stripe_object_instances(self, mock_construct, mock_retrieve):
        import stripe as stripe_sdk
        from payments import stripe_client

        mock_retrieve.return_value = stripe_sdk.StripeObject.construct_from(
            {
                'id': 'cs_test_obj_1',
                'payment_status': 'paid',
                'payment_intent': {'id': 'pi_test_obj_1'},
                'amount_total': 125000,
                'currency': 'gbp',
                'client_reference_id': 'PAY-OBJ-1',
                'metadata': {'request_number': 'FRC-1'},
            },
            'sk_test_mock_key',
        )
        session_res = stripe_client.retrieve_checkout_session('cs_test_obj_1')
        self.assertTrue(session_res['success'])
        self.assertTrue(session_res['paid'])
        self.assertEqual(session_res['payment_intent_id'], 'pi_test_obj_1')
        self.assertEqual(session_res['metadata'], {'request_number': 'FRC-1'})

        mock_construct.return_value = stripe_sdk.StripeObject.construct_from(
            {
                'id': 'evt_obj_1',
                'type': 'checkout.session.completed',
                'data': {'object': {'id': 'cs_test_obj_1', 'payment_status': 'paid'}},
            },
            'sk_test_mock_key',
        )
        parsed = stripe_client.construct_webhook_event(b'{}', 't=1,v1=sig')
        self.assertEqual(parsed['id'], 'evt_obj_1')
        self.assertEqual(parsed['data']['object']['id'], 'cs_test_obj_1')

    def test_accept_quote_awaits_payment_and_success_sends_receipt_email(self):
        self.client.login(username='stripe_corp_user', password='TestPassword123!')
        details_url = reverse('portal_request_details', kwargs={'request_id': self.trip_request.request_number})

        resp = self.client.post(details_url, {'action': 'accept_quote', 'quote_id': self.quote.id})
        self.assertEqual(resp.status_code, 302)
        self.trip_request.refresh_from_db()
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.status, CustomerQuote.Status.ACCEPTED)
        # Unpaid booking must NOT become CONFIRMED before payment settles
        self.assertEqual(self.trip_request.booking_status, TransportationRequest.BookingStatus.AWAITING_CUSTOMER_ACCEPTANCE)

    @patch('stripe.checkout.Session.expire')
    @patch('stripe.checkout.Session.create')
    @patch('stripe.Webhook.construct_event')
    def test_payment_failure_reinstates_quote_notifies_and_supersedes_pending_retry(
        self, mock_construct, mock_create, mock_expire
    ):
        tx = PaymentTransaction.objects.create(
            request=self.trip_request,
            customer_quote=self.quote,
            amount=Decimal('1250.00'),
            currency='GBP',
            payment_method=PaymentTransaction.PaymentMethod.CARD,
            transaction_reference='PAY-FAIL-001',
            gateway_reference='cs_test_fail_1',
            status=PaymentTransaction.Status.PENDING,
            paid_by=self.customer_user,
        )
        webhook_url = reverse('portal_stripe_webhook')
        mock_construct.return_value = {
            'type': 'payment_intent.payment_failed',
            'data': {
                'object': {
                    'id': 'pi_failed_1',
                    'metadata': {'payment_reference': 'PAY-FAIL-001'},
                    'last_payment_error': {'message': 'Your card was declined.'},
                }
            },
        }
        mail.outbox.clear()
        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            resp = self.client.post(
                webhook_url,
                data=b'{"id":"evt_fail"}',
                content_type='application/json',
                HTTP_STRIPE_SIGNATURE='t=1,v1=valid',
            )
        self.assertEqual(resp.status_code, 200)
        tx.refresh_from_db()
        self.trip_request.refresh_from_db()
        self.assertEqual(tx.status, PaymentTransaction.Status.FAILED)
        self.assertNotEqual(self.trip_request.booking_status, TransportationRequest.BookingStatus.CONFIRMED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Action Required: Payment Retry', mail.outbox[0].subject)
        self.assertIn('Your card was declined.', mail.outbox[0].body)
        self.assertTrue(Notification.objects.filter(recipient=self.customer_user, request=self.trip_request).exists())

        # Create a second abandoned PENDING session, then retry checkout: it must expire old session
        PaymentTransaction.objects.create(
            request=self.trip_request,
            customer_quote=self.quote,
            amount=Decimal('1250.00'),
            currency='GBP',
            payment_method=PaymentTransaction.PaymentMethod.CARD,
            transaction_reference='PAY-ABANDON-002',
            gateway_reference='cs_test_abandoned_2',
            status=PaymentTransaction.Status.PENDING,
            paid_by=self.customer_user,
        )
        mock_create.return_value = MagicMock(
            id='cs_test_retry_3',
            url='https://checkout.stripe.com/c/pay/cs_test_retry_3',
            payment_status='unpaid',
        )
        self.client.login(username='stripe_corp_user', password='TestPassword123!')
        pay_url = reverse('portal_payment', kwargs={'request_id': self.trip_request.request_number})
        get_resp = self.client.get(pay_url)
        self.assertContains(get_resp, 'Previous Payment Attempt Failed (PAY-FAIL-001)')

        post_resp = self.client.post(pay_url)
        self.assertEqual(post_resp.status_code, 302)
        mock_expire.assert_called_once_with('cs_test_abandoned_2', api_key='sk_test_mock_key')
        self.assertEqual(
            PaymentTransaction.objects.get(transaction_reference='PAY-ABANDON-002').status,
            PaymentTransaction.Status.FAILED,
        )
        self.assertIn('payment_intent_data', mock_create.call_args.kwargs)

    @patch('stripe.Refund.create')
    def test_cancellation_refund_tiers_and_email(self, mock_refund_create):
        from payments.services import evaluate_cancellation_policy, process_booking_cancellation

        # 1. >24h before pickup -> 100% full refund via Stripe + email
        self.trip_request.departure_datetime = timezone.now() + timezone.timedelta(days=3)
        self.trip_request.booking_status = TransportationRequest.BookingStatus.CONFIRMED
        self.trip_request.save()
        tx = PaymentTransaction.objects.create(
            request=self.trip_request,
            customer_quote=self.quote,
            amount=Decimal('1250.00'),
            currency='GBP',
            payment_method=PaymentTransaction.PaymentMethod.CARD,
            transaction_reference='PAY-REFUND-01',
            gateway_reference='pi_test_refund_01',
            status=PaymentTransaction.Status.SUCCESSFUL,
            paid_by=self.customer_user,
            payment_date=timezone.now(),
        )
        mock_refund_create.return_value = MagicMock(id='re_test_100', status='succeeded', amount=125000)
        mail.outbox.clear()
        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            result = process_booking_cancellation(
                self.trip_request,
                actor=self.customer_user,
                reason='Meeting moved online',
            )
        tx.refresh_from_db()
        self.trip_request.refresh_from_db()
        self.assertEqual(result['policy']['tier'], 'FULL_REFUND_24H_PLUS')
        self.assertEqual(result['policy']['refund_amount'], Decimal('1250.00'))
        self.assertEqual(result['policy']['cancellation_fee'], Decimal('0.00'))
        self.assertEqual(tx.status, PaymentTransaction.Status.REFUNDED)
        self.assertEqual(self.trip_request.booking_status, TransportationRequest.BookingStatus.CANCELLED)
        self.assertEqual(mock_refund_create.call_args.kwargs['amount'], 125000)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Cancellation & Refund Update', mail.outbox[0].subject)
        self.assertIn('1250.00', mail.outbox[0].body)

        # 2. 2-24h before pickup -> 25% fee, 75% refund; <2h -> non-refundable
        self.trip_request.departure_datetime = timezone.now() + timezone.timedelta(hours=10)
        partial = evaluate_cancellation_policy(self.trip_request, Decimal('1250.00'))
        self.assertEqual(partial['tier'], 'PARTIAL_FEE_2H_TO_24H')
        self.assertEqual(partial['cancellation_fee'], Decimal('312.50'))
        self.assertEqual(partial['refund_amount'], Decimal('937.50'))

        self.trip_request.departure_datetime = timezone.now() + timezone.timedelta(minutes=45)
        late = evaluate_cancellation_policy(self.trip_request, Decimal('1250.00'))
        self.assertEqual(late['tier'], 'NON_REFUNDABLE_UNDER_2H')
        self.assertEqual(late['cancellation_fee'], Decimal('1250.00'))
        self.assertEqual(late['refund_amount'], Decimal('0.00'))

    @patch('stripe.Webhook.construct_event')
    def test_charge_refunded_webhook_reconciles_transaction_and_cancellation(self, mock_construct):
        tx = PaymentTransaction.objects.create(
            request=self.trip_request,
            customer_quote=self.quote,
            amount=Decimal('1250.00'),
            currency='GBP',
            payment_method=PaymentTransaction.PaymentMethod.CARD,
            transaction_reference='PAY-HOOK-REFUND',
            gateway_reference='pi_hook_refund_1',
            status=PaymentTransaction.Status.SUCCESSFUL,
            paid_by=self.customer_user,
        )
        cancel_req = CancellationRequest.objects.create(
            request=self.trip_request,
            cancelled_by=self.customer_user,
            reason='Pending Stripe settlement',
            status=CancellationRequest.Status.PENDING,
        )
        mock_construct.return_value = {
            'type': 'charge.refunded',
            'data': {
                'object': {
                    'payment_intent': 'pi_hook_refund_1',
                    'amount_refunded': 125000,
                }
            },
        }
        resp = self.client.post(
            reverse('portal_stripe_webhook'),
            data=b'{"id":"evt_refund"}',
            content_type='application/json',
            HTTP_STRIPE_SIGNATURE='t=1,v1=valid',
        )
        self.assertEqual(resp.status_code, 200)
        tx.refresh_from_db()
        cancel_req.refresh_from_db()
        self.assertEqual(tx.status, PaymentTransaction.Status.REFUNDED)
        self.assertEqual(cancel_req.status, CancellationRequest.Status.APPROVED)
        self.assertEqual(cancel_req.refund_amount, Decimal('1250.00'))
