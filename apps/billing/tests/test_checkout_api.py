import logging
from unittest import mock

import stripe
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from apps.billing.models import Subscription
from apps.billing.services.checkout import mask_email
from apps.billing.tests.support import SESSION_URL, StripeMockMixin
from apps.tenants.models import Tenant
from apps.users.models import User

EMAIL = 'new.customer@example.com'


def make_user(email, role='customer', **extra):
    user = User.objects.create(email=email, first_name='T', password='!', **extra)
    if role:
        user.user_permissions.add(Permission.objects.get(codename=role))
    return user


def expected_signup_params(email=EMAIL, trial=True):
    metadata = {'app': 'techtrackpro', 'flow': 'signup'}
    params = {
        'mode': 'subscription',
        'line_items': [{'price': 'price_test_dummy', 'quantity': 1}],
        'allowed_payment_method_types': ['card'],
        'payment_method_collection': 'always',
        'adaptive_pricing': {'enabled': False},
        'customer_email': email,
        'metadata': dict(metadata),
        'subscription_data': {'metadata': dict(metadata)},
        'success_url': 'https://app.example.test/welcome?session_id={CHECKOUT_SESSION_ID}',
        'cancel_url': 'https://www.example.test/#pricing',
    }
    if trial:
        params['subscription_data']['trial_period_days'] = 14
    return params


class CheckoutSessionTests(StripeMockMixin, TestCase):
    url = '/v1/billing/checkout-session/'

    def post(self, body=None, **extra):
        return self.client.post(
            self.url, {'email': EMAIL} if body is None else body,
            content_type='application/json', **extra,
        )

    def created(self):
        create = self.stripe.v1.checkout.sessions.create
        create.assert_called_once()
        args, kwargs = create.call_args
        return args[0], kwargs['options']

    def test_the_route_name(self):
        self.assertEqual(reverse('billing:checkout-session'), self.url)

    def test_success_returns_the_url_in_the_envelope(self):
        response = self.post()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {'data': {'url': SESSION_URL}, 'message': 'Success', 'success': True},
        )
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_an_eligible_email_gets_exactly_the_expected_session_with_a_trial(self):
        self.post()

        params, options = self.created()
        self.assertEqual(params, expected_signup_params())
        self.assertIn('idempotency_key', options)
        self.assertEqual(set(options), {'idempotency_key'})

    def test_the_success_url_keeps_the_placeholder_literally(self):
        self.post()
        params, _ = self.created()
        self.assertTrue(params['success_url'].endswith('?session_id={CHECKOUT_SESSION_ID}'))
        self.assertNotIn('%7B', params['success_url'])

    def test_the_email_is_trimmed_and_lowercased_for_stripe(self):
        self.post({'email': '  New.Customer@Example.COM  '})
        params, _ = self.created()
        self.assertEqual(params['customer_email'], EMAIL)

    def test_trial_is_denied_by_an_existing_subscription_row_case_insensitively(self):
        Subscription.objects.create(tenant=Tenant.objects.create(), billing_email='NEW.Customer@example.com')

        response = self.post()

        self.assertEqual(response.status_code, 200)
        params, _ = self.created()
        self.assertEqual(params, expected_signup_params(trial=False))
        self.assertNotIn('trial_period_days', params['subscription_data'])
        self.stripe.v1.customers.list.assert_not_called()

    def test_trial_is_denied_by_an_existing_stripe_customer(self):
        self.stripe.v1.customers.list.return_value = {'data': [{'id': 'cus_old'}]}

        self.post()

        params, _ = self.created()
        self.assertEqual(params, expected_signup_params(trial=False))
        self.stripe.v1.customers.list.assert_called_once_with({'email': EMAIL, 'limit': 1})

    def test_both_the_lowercased_and_the_typed_email_are_looked_up(self):
        typed = 'New.Customer@Example.com'

        self.post({'email': typed})

        calls = [c.args[0] for c in self.stripe.v1.customers.list.call_args_list]
        self.assertEqual(calls, [
            {'email': EMAIL, 'limit': 1},
            {'email': typed, 'limit': 1},
        ])
        params, _ = self.created()
        self.assertIn('trial_period_days', params['subscription_data'])

    def test_a_customer_found_under_the_typed_spelling_denies_the_trial(self):
        typed = 'New.Customer@Example.com'
        self.stripe.v1.customers.list.side_effect = lambda params: (
            {'data': [{'id': 'cus_old'}]} if params['email'] == typed else {'data': []}
        )

        self.post({'email': typed})

        params, _ = self.created()
        self.assertNotIn('trial_period_days', params['subscription_data'])

    def test_a_stripe_lookup_failure_is_502_and_creates_no_session(self):
        self.stripe.v1.customers.list.side_effect = stripe.APIConnectionError('Network error mentioning internals')

        response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'billing_unavailable')
        self.assertEqual(response.json()['success'], False)
        self.assertNotIn('internals', response.content.decode())
        self.stripe.v1.checkout.sessions.create.assert_not_called()

    def test_a_session_creation_failure_is_502_with_a_generic_message(self):
        self.stripe.v1.checkout.sessions.create.side_effect = stripe.InvalidRequestError(
            'No such price: price_secret_thing', param='price',
        )

        response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'billing_unavailable')
        self.assertNotIn('price_secret_thing', response.content.decode())

    def test_a_session_with_no_url_is_502(self):
        self.stripe.v1.checkout.sessions.create.return_value = {'id': 'cs_test_abc123', 'url': None}
        response = self.post()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'billing_unavailable')

    def test_missing_configuration_is_503(self):
        from django.test import override_settings
        for name in ('STRIPE_SECRET_KEY', 'STRIPE_PRICE_ID'):
            with self.subTest(missing=name):
                self.stripe.reset_mock()
                with override_settings(**{name: ''}):
                    if name == 'STRIPE_SECRET_KEY':
                        # The real client builder raises when the key is empty.
                        from apps.billing.services.stripe_client import StripeNotConfigured
                        patcher = mock.patch(
                            'apps.billing.services.stripe_client.get_client',
                            side_effect=StripeNotConfigured('STRIPE_SECRET_KEY is not set.'),
                        )
                        patcher.start()
                        self.addCleanup(patcher.stop)
                    response = self.post()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['code'], 'billing_not_configured')
                self.stripe.v1.checkout.sessions.create.assert_not_called()

    def test_an_existing_user_is_409_with_no_stripe_call_for_any_case_role_or_status(self):
        make_user('Mixed.Case@Example.com')
        make_user('staff@example.com', role='admin')
        make_user('gone@example.com', is_active=False)

        for typed in ('mixed.case@example.com', 'MIXED.CASE@EXAMPLE.COM', 'staff@example.com', 'gone@example.com'):
            with self.subTest(email=typed):
                response = self.post({'email': typed})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()['code'], 'account_exists')
                self.assertFalse(response.json()['success'])
        self.assertFalse(self.stripe.mock_calls)

    def test_an_invalid_or_missing_email_is_400_with_no_stripe_call(self):
        for body in ({}, {'email': ''}, {'email': 'not-an-email'}, {'email': 'a@'}, {'email': None}, {'email': 'x' * 300 + '@example.com'}):
            with self.subTest(body=body):
                self.assertEqual(self.post(body).status_code, 400)
        self.assertFalse(self.stripe.mock_calls)

    def test_nothing_but_the_email_is_read_from_the_body(self):
        self.post({
            'email': EMAIL, 'price': 'price_attacker', 'trial_period_days': 365,
            'success_url': 'https://evil.example', 'cancel_url': 'https://evil.example',
            'line_items': [{'price': 'price_attacker', 'quantity': 99}], 'mode': 'payment',
            'subscription_data': {'trial_period_days': 365}, 'customer': 'cus_victim',
        })

        params, _ = self.created()
        self.assertEqual(params, expected_signup_params())

    def test_urls_come_from_settings_not_the_request(self):
        self.post(HTTP_ORIGIN='https://evil.example', HTTP_HOST='evil.example', HTTP_REFERER='https://evil.example/x')
        params, _ = self.created()
        self.assertTrue(params['success_url'].startswith('https://app.example.test/'))
        self.assertTrue(params['cancel_url'].startswith('https://www.example.test/'))

    def test_only_post_is_allowed(self):
        for method in ('get', 'put', 'patch', 'delete'):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(self.url).status_code, 405)
        self.assertFalse(self.stripe.mock_calls)

    def test_a_bad_authorization_header_does_not_block_the_public_endpoint(self):
        self.assertEqual(self.post(HTTP_AUTHORIZATION='Bearer not-a-real-token').status_code, 200)

    def test_the_eleventh_request_in_an_hour_is_429(self):
        statuses = [self.post().status_code for _ in range(11)]
        self.assertEqual(statuses, [200] * 10 + [429])

    def test_a_forged_forwarded_for_prefix_does_not_escape_the_limit(self):
        statuses = [
            self.post(HTTP_X_FORWARDED_FOR=f'10.0.0.{n}, 203.0.113.9').status_code for n in range(11)
        ]
        self.assertEqual(statuses, [200] * 10 + [429])

    def test_another_client_address_has_its_own_budget(self):
        for _ in range(10):
            self.post(HTTP_X_FORWARDED_FOR='203.0.113.9')
        self.assertEqual(self.post(HTTP_X_FORWARDED_FOR='203.0.113.9').status_code, 429)
        self.assertEqual(self.post(HTTP_X_FORWARDED_FOR='203.0.113.10').status_code, 200)


class CheckoutIdempotencyTests(StripeMockMixin, TestCase):
    url = '/v1/billing/checkout-session/'

    def key(self, email=EMAIL, tick=1_000_000):
        self.stripe.reset_mock()
        self.stripe.v1.customers.list.return_value = {'data': []}
        self.stripe.v1.checkout.sessions.create.return_value = {'id': 'cs_test_abc123', 'url': SESSION_URL}
        with mock.patch('apps.billing.services.checkout.time.time', return_value=tick):
            self.client.post(self.url, {'email': email}, content_type='application/json')
        return self.stripe.v1.checkout.sessions.create.call_args.kwargs['options']['idempotency_key']

    def test_a_double_click_sends_the_same_key(self):
        self.assertEqual(self.key(), self.key(tick=1_000_000 + 30))

    def test_a_different_email_sends_a_different_key(self):
        self.assertNotEqual(self.key(), self.key('someone.else@example.com'))

    def test_a_later_window_sends_a_new_key(self):
        self.assertNotEqual(self.key(), self.key(tick=1_000_000 + 301))

    def test_an_eligibility_change_sends_a_new_key(self):
        first = self.key()
        Subscription.objects.create(tenant=Tenant.objects.create(), billing_email=EMAIL)
        self.assertNotEqual(first, self.key())

    def test_the_key_never_contains_the_email(self):
        key = self.key()
        self.assertNotIn('example', key)
        self.assertNotIn('customer', key)
        self.assertLessEqual(len(key), 255)


class CheckoutLoggingTests(StripeMockMixin, TestCase):
    def test_no_log_line_contains_the_email_on_a_stripe_failure(self):
        self.stripe.v1.customers.list.side_effect = stripe.APIConnectionError(f'cannot reach for {EMAIL}')

        with self.assertLogs('apps.billing', level='DEBUG') as logs:
            self.client.post('/v1/billing/checkout-session/', {'email': EMAIL}, content_type='application/json')

        text = '\n'.join(logs.output)
        self.assertIn('APIConnectionError', text)
        self.assertNotIn(EMAIL, text)


class MaskEmailTests(TestCase):
    def test_masks_the_local_part(self):
        self.assertEqual(mask_email('bob@gmail.com'), 'b***@gmail.com')
        self.assertEqual(mask_email('ada.lovelace@example.co.uk'), 'a***@example.co.uk')

    def test_a_multi_character_local_part_never_appears_whole(self):
        for email in ('bob@gmail.com', 'alexander@example.com', 'x1@example.com'):
            local = email.split('@')[0]
            self.assertNotIn(local, mask_email(email))

    def test_missing_or_malformed_values_give_an_empty_string(self):
        for value in (None, '', 'no-at-sign', '@example.com', 'bob@'):
            with self.subTest(value=value):
                self.assertEqual(mask_email(value), '')


SESSION_ID = 'cs_test_a1B2c3D4e5F6g7H8i9J0'


def stripe_session(**over):
    data = {
        'id': SESSION_ID, 'mode': 'subscription', 'status': 'complete',
        'metadata': {'app': 'techtrackpro', 'flow': 'signup'},
        'customer_details': {'email': 'bob.builder@gmail.com'},
    }
    data.update(over)
    return data


class CheckoutStatusTests(StripeMockMixin, TestCase):
    url = '/v1/billing/checkout-status/'

    def get(self, session_id=SESSION_ID, **extra):
        query = {} if session_id is None else {'session_id': session_id}
        return self.client.get(self.url, query, **extra)

    def make_row(self, **fields):
        return Subscription.objects.create(
            tenant=Tenant.objects.create(), stripe_checkout_session_id=SESSION_ID, **fields,
        )

    def test_the_route_name(self):
        self.assertEqual(reverse('billing:checkout-status'), self.url)

    def test_a_row_with_a_status_is_ready(self):
        self.make_row(status='trialing', billing_email='bob.builder@gmail.com')

        response = self.get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {'data': {'state': 'ready', 'email_masked': 'b***@gmail.com'}, 'message': 'Success', 'success': True},
        )
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertFalse(self.stripe.mock_calls)

    def test_a_row_with_a_blank_status_is_pending(self):
        self.make_row(billing_email='bob.builder@gmail.com')
        self.assertEqual(self.get().json()['data'], {'state': 'pending', 'email_masked': 'b***@gmail.com'})

    def test_a_row_with_no_email_gives_an_empty_string_not_null(self):
        self.make_row(status='active')
        self.assertEqual(self.get().json()['data'], {'state': 'ready', 'email_masked': ''})

    def test_no_row_and_a_completed_session_of_ours_is_pending(self):
        self.stripe.v1.checkout.sessions.retrieve.return_value = stripe_session()

        response = self.get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data'], {'state': 'pending', 'email_masked': 'b***@gmail.com'})
        self.stripe.v1.checkout.sessions.retrieve.assert_called_once_with(SESSION_ID)

    def test_the_email_falls_back_to_customer_email(self):
        self.stripe.v1.checkout.sessions.retrieve.return_value = stripe_session(
            customer_details=None, customer_email='carol@example.com',
        )
        self.assertEqual(self.get().json()['data']['email_masked'], 'c***@example.com')

    def test_no_email_anywhere_gives_an_empty_string(self):
        self.stripe.v1.checkout.sessions.retrieve.return_value = stripe_session(customer_details=None)
        self.assertEqual(self.get().json()['data']['email_masked'], '')

    def test_the_response_never_contains_the_full_address_or_local_part(self):
        self.stripe.v1.checkout.sessions.retrieve.return_value = stripe_session()
        body = self.get().content.decode()
        self.assertNotIn('bob.builder', body)
        self.assertNotIn('bob.builder@gmail.com', body)

    def test_a_real_stripe_object_works_too(self):
        self.stripe.v1.checkout.sessions.retrieve.return_value = stripe.checkout.Session.construct_from(
            stripe_session(), 'test-key-not-real',
        )
        self.assertEqual(self.get().json()['data']['state'], 'pending')

    def test_every_not_found_reason_gets_the_same_404_body(self):
        unknown = stripe.InvalidRequestError('No such checkout.session', param='session', code='resource_missing')
        cases = {
            'malformed': dict(session_id='abc'),
            'wrong prefix': dict(session_id='cs_foo_1234567890'),
            'empty id': dict(session_id=''),
            'missing id': dict(session_id=None),
            'no suffix': dict(session_id='cs_test_'),
            'too long': dict(session_id='cs_test_' + 'a' * 500),
            'symbols': dict(session_id='cs_test_abc-def_12345678'),
            'unknown to stripe': dict(raises=unknown),
            'not ours': dict(session=stripe_session(metadata={'app': 'someone-else'})),
            'no metadata': dict(session=stripe_session(metadata={})),
            'payment mode': dict(session=stripe_session(mode='payment')),
            'not complete': dict(session=stripe_session(status='open')),
            'expired': dict(session=stripe_session(status='expired')),
        }
        bodies = {}
        for name, case in cases.items():
            with self.subTest(case=name):
                self.stripe.reset_mock()
                self.stripe.v1.checkout.sessions.retrieve.side_effect = case.get('raises')
                self.stripe.v1.checkout.sessions.retrieve.return_value = case.get('session')
                response = self.get(case.get('session_id', SESSION_ID))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response['Cache-Control'], 'no-store')
                bodies[name] = response.content
        self.assertEqual(len(set(bodies.values())), 1)

    def test_a_malformed_id_never_reaches_stripe(self):
        for bad in ('abc', 'cs_test_', 'x' * 500, ''):
            self.get(bad)
        self.assertFalse(self.stripe.mock_calls)

    def test_a_live_mode_id_is_accepted_in_shape(self):
        self.stripe.v1.checkout.sessions.retrieve.return_value = stripe_session()
        self.assertEqual(self.get('cs_live_a1B2c3D4e5F6g7H8').status_code, 200)

    def test_a_stripe_failure_is_502(self):
        self.stripe.v1.checkout.sessions.retrieve.side_effect = stripe.APIConnectionError('down')
        response = self.get()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['code'], 'billing_unavailable')
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_a_stripe_rate_limit_is_502_not_404(self):
        self.stripe.v1.checkout.sessions.retrieve.side_effect = stripe.RateLimitError('slow down')
        self.assertEqual(self.get().status_code, 502)

    def test_missing_configuration_is_503(self):
        from apps.billing.services.stripe_client import StripeNotConfigured
        with mock.patch(
            'apps.billing.services.stripe_client.get_client', side_effect=StripeNotConfigured('no key'),
        ):
            response = self.get()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['code'], 'billing_not_configured')

    def test_it_is_read_only(self):
        for method in ('post', 'put', 'patch', 'delete'):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(self.url).status_code, 405)

    def test_the_sixty_first_request_in_a_minute_is_429(self):
        self.make_row(status='active')
        statuses = [self.get().status_code for _ in range(61)]
        self.assertEqual(statuses, [200] * 60 + [429])

    def test_it_changes_no_data(self):
        self.stripe.v1.checkout.sessions.retrieve.return_value = stripe_session()
        before = (User.objects.count(), Tenant.objects.count(), Subscription.objects.count())
        self.get()
        self.assertEqual((User.objects.count(), Tenant.objects.count(), Subscription.objects.count()), before)
