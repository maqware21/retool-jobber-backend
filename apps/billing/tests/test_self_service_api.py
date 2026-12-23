from unittest import mock

import stripe
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.billing.api.self_service import (
    BillingSelfServiceView,
    PortalSessionView,
    ResubscribeSessionView,
)
from apps.billing.models import Subscription
from apps.billing.tests.support import PORTAL_URL, SESSION_URL, StripeMockMixin
from apps.tenants.models import Tenant
from apps.users.models import User
from helpers.user_permissions import CustomerPermission

PORTAL = '/v1/billing/portal-session/'
RESUBSCRIBE = '/v1/billing/resubscribe-session/'


def make_user(email, role='customer', tenant=None, **extra):
    user = User.objects.create(email=email, first_name='T', password='!', tenant=tenant, **extra)
    if role:
        user.user_permissions.add(Permission.objects.get(codename=role))
    return user


def make_customer(email='owner@example.com', customer_id='cus_mine', **row):
    """A customer user whose tenant has a Subscription row."""
    tenant = Tenant.objects.create()
    user = make_user(email, tenant=tenant)
    row.setdefault('status', 'canceled')
    subscription = Subscription.objects.create(
        tenant=tenant, stripe_customer_id=customer_id, **row,
    )
    return user, subscription


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def expected_resubscribe_params(tenant_id, customer_id='cus_mine'):
    metadata = {'app': 'techtrackpro', 'flow': 'resubscribe', 'tenant_id': str(tenant_id)}
    return {
        'mode': 'subscription',
        'line_items': [{'price': 'price_test_dummy', 'quantity': 1}],
        'allowed_payment_method_types': ['card'],
        'payment_method_collection': 'always',
        'adaptive_pricing': {'enabled': False},
        'customer': customer_id,
        'metadata': dict(metadata),
        'subscription_data': {'metadata': dict(metadata)},
        'success_url': 'https://app.example.test/?billing=resubscribed',
        'cancel_url': 'https://app.example.test/',
    }


class AccessTests(StripeMockMixin, TestCase):
    """Who can reach the two views at all; the same for both."""

    def test_the_route_names(self):
        self.assertEqual(reverse('billing:portal-session'), PORTAL)
        self.assertEqual(reverse('billing:resubscribe-session'), RESUBSCRIBE)

    def test_unauthenticated_is_401_and_calls_nothing(self):
        for url in (PORTAL, RESUBSCRIBE):
            with self.subTest(url=url):
                response = self.client.post(url, {}, content_type='application/json')
                self.assertEqual(response.status_code, 401)
        self.assertFalse(self.stripe.mock_calls)

    def test_a_garbage_token_is_401(self):
        response = self.client.post(PORTAL, {}, content_type='application/json', HTTP_AUTHORIZATION='Bearer nope')
        self.assertEqual(response.status_code, 401)

    def test_non_customer_roles_are_403_and_call_nothing(self):
        roles = {
            'admin': make_user('admin@example.com', role='admin'),
            'superuser': make_user('root@example.com', role='customer', is_superuser=True),
            'no role': make_user('norole@example.com', role=None),
        }
        for name, user in roles.items():
            for url in (PORTAL, RESUBSCRIBE):
                with self.subTest(role=name, url=url):
                    response = client_for(user).post(url, {}, format='json')
                    self.assertEqual(response.status_code, 403)
        self.assertFalse(self.stripe.mock_calls)

    def test_a_real_jwt_works(self):
        user, _ = make_customer()
        token = str(RefreshToken.for_user(user).access_token)

        response = self.client.post(
            PORTAL, {}, content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token}',
        )

        self.assertEqual(response.status_code, 200)

    def test_wrong_methods_are_405(self):
        user, _ = make_customer()
        for url in (PORTAL, RESUBSCRIBE):
            for method in ('get', 'put', 'patch', 'delete'):
                with self.subTest(url=url, method=method):
                    self.assertEqual(getattr(client_for(user), method)(url).status_code, 405)
        self.assertFalse(self.stripe.mock_calls)

    def test_both_views_share_one_base_class_that_is_marked_exempt(self):
        self.assertTrue(issubclass(PortalSessionView, BillingSelfServiceView))
        self.assertTrue(issubclass(ResubscribeSessionView, BillingSelfServiceView))
        self.assertTrue(BillingSelfServiceView.billing_lock_exempt)
        self.assertNotIn(CustomerPermission, BillingSelfServiceView.permission_classes)

    def test_they_do_not_depend_on_customer_permission(self):
        user, _ = make_customer()
        with mock.patch.object(CustomerPermission, 'has_permission', return_value=False):
            self.assertEqual(client_for(user).post(PORTAL, {}, format='json').status_code, 200)
            self.assertEqual(client_for(user).post(RESUBSCRIBE, {}, format='json').status_code, 200)


class NoBillingAccountTests(StripeMockMixin, TestCase):
    def assert_no_billing_account(self, user):
        for url in (PORTAL, RESUBSCRIBE):
            with self.subTest(url=url):
                response = client_for(user).post(url, {}, format='json')
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['code'], 'no_billing_account')
                self.assertFalse(response.json()['success'])
        self.assertFalse(self.stripe.mock_calls)

    def test_a_customer_with_no_tenant(self):
        self.assert_no_billing_account(make_user('a@example.com'))

    def test_a_tenant_with_no_subscription_row(self):
        self.assert_no_billing_account(make_user('b@example.com', tenant=Tenant.objects.create()))

    def test_an_exempt_row(self):
        user, _ = make_customer(billing_exempt=True, status='')
        self.assert_no_billing_account(user)

    def test_an_exempt_row_with_a_customer_id_is_still_refused(self):
        user, _ = make_customer(billing_exempt=True, status='canceled', customer_id='cus_exempt')
        self.assert_no_billing_account(user)

    def test_a_row_with_no_stripe_customer(self):
        user, _ = make_customer(customer_id=None, status='canceled')
        self.assert_no_billing_account(user)


class PortalSessionTests(StripeMockMixin, TestCase):
    def post(self, user, body=None):
        return client_for(user).post(PORTAL, body or {}, format='json')

    def test_success_sends_exactly_the_expected_parameters(self):
        user, _ = make_customer()

        response = self.post(user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {'data': {'url': PORTAL_URL}, 'message': 'Success', 'success': True},
        )
        self.assertEqual(response['Cache-Control'], 'no-store')
        create = self.stripe.v1.billing_portal.sessions.create
        create.assert_called_once()
        args, kwargs = create.call_args
        self.assertEqual(args[0], {'customer': 'cus_mine', 'return_url': 'https://app.example.test/'})
        self.assertEqual(set(kwargs['options']), {'idempotency_key'})

    def test_it_works_for_every_subscription_status(self):
        for status in ('canceled', 'incomplete_expired', 'past_due', 'unpaid', 'active', 'trialing', 'paused', ''):
            with self.subTest(status=status):
                self.stripe.reset_mock()
                user, _ = make_customer(email=f'{status or "blank"}@example.com', customer_id=f'cus_{status or "blank"}', status=status)
                self.assertEqual(self.post(user).status_code, 200)
                self.assertEqual(
                    self.stripe.v1.billing_portal.sessions.create.call_args.args[0]['customer'],
                    f'cus_{status or "blank"}',
                )

    def test_the_customer_id_is_never_read_from_the_request(self):
        user, _ = make_customer()
        Subscription.objects.create(tenant=Tenant.objects.create(), stripe_customer_id='cus_other')

        self.post(user, {
            'customer': 'cus_other', 'stripe_customer_id': 'cus_other', 'tenant_id': 999,
            'return_url': 'https://evil.example', 'configuration': 'bpc_evil',
        })

        params = self.stripe.v1.billing_portal.sessions.create.call_args.args[0]
        self.assertEqual(params, {'customer': 'cus_mine', 'return_url': 'https://app.example.test/'})

    def test_one_tenant_never_reaches_another_tenants_customer(self):
        alice, _ = make_customer('alice@example.com', customer_id='cus_alice')
        bob, _ = make_customer('bob@example.com', customer_id='cus_bob')

        self.post(alice)
        self.post(bob)

        customers = [c.args[0]['customer'] for c in self.stripe.v1.billing_portal.sessions.create.call_args_list]
        self.assertEqual(customers, ['cus_alice', 'cus_bob'])

    def test_a_user_in_a_tenant_without_a_row_cannot_borrow_another_row(self):
        make_customer('alice@example.com', customer_id='cus_alice')
        stray = make_user('stray@example.com', tenant=Tenant.objects.create())

        self.assertEqual(self.post(stray).status_code, 400)
        self.stripe.v1.billing_portal.sessions.create.assert_not_called()

    def test_a_stripe_failure_is_502_with_a_generic_message(self):
        user, _ = make_customer()
        self.stripe.v1.billing_portal.sessions.create.side_effect = stripe.InvalidRequestError(
            'No such customer: cus_mine secret detail', param='customer',
        )

        response = self.post(user)

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'billing_unavailable')
        self.assertNotIn('secret detail', response.content.decode())

    def test_missing_configuration_is_503(self):
        from apps.billing.services.stripe_client import StripeNotConfigured
        user, _ = make_customer()
        with mock.patch(
            'apps.billing.services.stripe_client.get_client', side_effect=StripeNotConfigured('no key'),
        ):
            response = self.post(user)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['code'], 'billing_not_configured')

    def test_a_session_with_no_url_is_502(self):
        user, _ = make_customer()
        self.stripe.v1.billing_portal.sessions.create.return_value = {'id': 'bps_1'}
        self.assertEqual(self.post(user).status_code, 502)

    def test_the_idempotency_key_is_stable_within_a_minute_and_changes_after(self):
        user, _ = make_customer()
        keys = []
        for tick in (5_000_000, 5_000_020, 5_000_061):
            with mock.patch('apps.billing.services.checkout.time.time', return_value=tick):
                self.post(user)
            keys.append(self.stripe.v1.billing_portal.sessions.create.call_args.kwargs['options']['idempotency_key'])
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])
        self.assertNotIn('cus_mine', keys[0])

    def test_the_twenty_first_request_in_an_hour_is_429_per_user(self):
        alice, _ = make_customer('alice@example.com', customer_id='cus_alice')
        bob, _ = make_customer('bob@example.com', customer_id='cus_bob')

        statuses = [self.post(alice).status_code for _ in range(21)]

        self.assertEqual(statuses, [200] * 20 + [429])
        self.assertEqual(self.post(bob).status_code, 200)

    def test_real_stripe_objects_work(self):
        user, _ = make_customer()
        self.stripe.v1.billing_portal.sessions.create.return_value = stripe.billing_portal.Session.construct_from(
            {'id': 'bps_1', 'url': PORTAL_URL}, 'test-key-not-real',
        )
        self.assertEqual(self.post(user).json()['data']['url'], PORTAL_URL)


class ResubscribeSessionTests(StripeMockMixin, TestCase):
    def post(self, user, body=None):
        return client_for(user).post(RESUBSCRIBE, body or {}, format='json')

    def test_a_canceled_subscription_gets_exactly_the_expected_session_with_no_trial(self):
        user, subscription = make_customer(status='canceled')

        response = self.post(user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {'data': {'url': SESSION_URL}, 'message': 'Success', 'success': True},
        )
        self.assertEqual(response['Cache-Control'], 'no-store')
        create = self.stripe.v1.checkout.sessions.create
        create.assert_called_once()
        args, kwargs = create.call_args
        self.assertEqual(args[0], expected_resubscribe_params(subscription.tenant_id))
        self.assertNotIn('trial_period_days', args[0]['subscription_data'])
        self.assertNotIn('customer_email', args[0])
        self.assertEqual(set(kwargs['options']), {'idempotency_key'})

    def test_incomplete_expired_is_resubscribable(self):
        user, subscription = make_customer(status='incomplete_expired')
        self.assertEqual(self.post(user).status_code, 200)
        self.assertEqual(
            self.stripe.v1.checkout.sessions.create.call_args.args[0],
            expected_resubscribe_params(subscription.tenant_id),
        )

    def test_every_other_status_is_409_and_creates_nothing(self):
        for status in ('trialing', 'active', 'past_due', 'unpaid', 'incomplete', 'paused', '', 'something_new'):
            with self.subTest(status=status):
                self.stripe.reset_mock()
                user, _ = make_customer(email=f'{status or "blank"}@example.com', customer_id=f'cus_{status or "blank"}', status=status)

                response = self.post(user)

                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['code'], 'not_resubscribable')
                self.assertFalse(response.json()['success'])
                self.assertFalse(self.stripe.mock_calls)

    def test_the_metadata_uses_the_provisioning_constants(self):
        from apps.billing.services import provisioning
        user, subscription = make_customer()
        self.post(user)
        metadata = self.stripe.v1.checkout.sessions.create.call_args.args[0]['metadata']
        self.assertEqual(metadata[provisioning.METADATA_FLOW], provisioning.METADATA_FLOW_RESUBSCRIBE)
        self.assertEqual(metadata[provisioning.METADATA_TENANT_ID], str(subscription.tenant_id))

    def test_the_session_is_accepted_by_provisioning_as_a_resubscribe(self):
        from apps.billing.services.provisioning import Outcome, provision_from_checkout_session
        user, subscription = make_customer(stripe_subscription_id='sub_old')
        self.post(user)
        params = self.stripe.v1.checkout.sessions.create.call_args.args[0]

        result = provision_from_checkout_session({
            'id': 'cs_test_new', 'mode': 'subscription', 'status': 'complete',
            'customer': 'cus_mine', 'subscription': 'sub_new', 'metadata': params['metadata'],
        })

        self.assertEqual(result.outcome, Outcome.RESUBSCRIBED)
        subscription.refresh_from_db()
        self.assertEqual(subscription.stripe_subscription_id, 'sub_new')

    def test_stripe_is_asked_about_live_subscriptions_for_this_customer_only(self):
        user, _ = make_customer()
        self.post(user)
        self.stripe.v1.subscriptions.list.assert_called_once_with({'customer': 'cus_mine', 'limit': 10})

    def test_a_live_subscription_in_stripe_blocks_it_even_if_the_local_row_is_stale(self):
        user, _ = make_customer(status='canceled')
        self.stripe.v1.subscriptions.list.return_value = {'data': [{'id': 'sub_new', 'status': 'active'}]}

        response = self.post(user)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'not_resubscribable')
        self.stripe.v1.checkout.sessions.create.assert_not_called()

    def test_ended_subscriptions_in_stripe_do_not_block_it(self):
        user, _ = make_customer(status='canceled')
        self.stripe.v1.subscriptions.list.return_value = {'data': [
            {'id': 'sub_a', 'status': 'canceled'}, {'id': 'sub_b', 'status': 'incomplete_expired'},
        ]}
        self.assertEqual(self.post(user).status_code, 200)

    def test_a_failed_live_subscription_check_is_502_and_creates_nothing(self):
        user, _ = make_customer(status='canceled')
        self.stripe.v1.subscriptions.list.side_effect = stripe.APIConnectionError('down')

        response = self.post(user)

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'billing_unavailable')
        self.stripe.v1.checkout.sessions.create.assert_not_called()

    def test_the_customer_and_tenant_are_never_read_from_the_request(self):
        user, subscription = make_customer(status='canceled')
        Subscription.objects.create(tenant=Tenant.objects.create(), stripe_customer_id='cus_other', status='canceled')

        self.post(user, {
            'customer': 'cus_other', 'tenant_id': 999, 'trial_period_days': 30, 'price': 'price_evil',
            'success_url': 'https://evil.example', 'metadata': {'tenant_id': '999'},
        })

        self.assertEqual(
            self.stripe.v1.checkout.sessions.create.call_args.args[0],
            expected_resubscribe_params(subscription.tenant_id),
        )

    def test_one_tenant_never_reaches_another_tenants_customer(self):
        alice, alice_row = make_customer('alice@example.com', customer_id='cus_alice')
        bob, bob_row = make_customer('bob@example.com', customer_id='cus_bob')

        self.post(alice)
        self.post(bob)

        sent = [c.args[0] for c in self.stripe.v1.checkout.sessions.create.call_args_list]
        self.assertEqual([p['customer'] for p in sent], ['cus_alice', 'cus_bob'])
        self.assertEqual(
            [p['metadata']['tenant_id'] for p in sent],
            [str(alice_row.tenant_id), str(bob_row.tenant_id)],
        )

    def test_a_stripe_failure_is_502_with_a_generic_message(self):
        user, _ = make_customer()
        self.stripe.v1.checkout.sessions.create.side_effect = stripe.InvalidRequestError(
            'No such price: secret detail', param='price',
        )
        response = self.post(user)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'billing_unavailable')
        self.assertNotIn('secret detail', response.content.decode())

    def test_missing_configuration_is_503(self):
        user, _ = make_customer()
        for name in ('STRIPE_PRICE_ID',):
            with self.subTest(missing=name), override_settings(**{name: ''}):
                response = self.post(user)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['code'], 'billing_not_configured')
        self.stripe.v1.checkout.sessions.create.assert_not_called()

    def test_a_missing_key_is_503(self):
        from apps.billing.services.stripe_client import StripeNotConfigured
        user, _ = make_customer()
        with mock.patch(
            'apps.billing.services.stripe_client.get_client', side_effect=StripeNotConfigured('no key'),
        ):
            response = self.post(user)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['code'], 'billing_not_configured')

    def test_the_idempotency_key_is_stable_within_a_window_and_changes_after(self):
        user, _ = make_customer()
        keys = []
        for tick in (7_000_000, 7_000_030, 7_000_301):
            with mock.patch('apps.billing.services.checkout.time.time', return_value=tick):
                self.post(user)
            keys.append(self.stripe.v1.checkout.sessions.create.call_args.kwargs['options']['idempotency_key'])
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])

    def test_the_twenty_first_request_in_an_hour_is_429(self):
        user, _ = make_customer(status='active')
        statuses = [self.post(user).status_code for _ in range(21)]
        self.assertEqual(statuses, [409] * 20 + [429])

    def test_the_two_views_share_one_throttle_budget_per_user(self):
        user, _ = make_customer(status='canceled')
        for _ in range(20):
            client_for(user).post(PORTAL, {}, format='json')
        self.assertEqual(self.post(user).status_code, 429)

    def test_real_stripe_objects_work(self):
        user, _ = make_customer()
        self.stripe.v1.subscriptions.list.return_value = stripe.ListObject.construct_from(
            {'object': 'list', 'data': [{'id': 'sub_a', 'object': 'subscription', 'status': 'canceled'}]},
            'test-key-not-real',
        )
        self.stripe.v1.checkout.sessions.create.return_value = stripe.checkout.Session.construct_from(
            {'id': 'cs_test_abc123', 'url': SESSION_URL}, 'test-key-not-real',
        )
        self.assertEqual(self.post(user).json()['data']['url'], SESSION_URL)
