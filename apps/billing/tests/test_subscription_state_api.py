from django.test import TestCase, override_settings
from django.urls import reverse

from apps.billing.models import Subscription
from apps.billing.tests.lock_support import (
    PERIOD_END,
    TRIAL_END,
    bearer,
    make_billed_customer,
    make_user,
)
from apps.billing.tests.support import StripeMockMixin
from apps.tenants.models import Tenant

URL = '/v1/billing/subscription/'

NOT_BILLED = {
    'is_billed': False,
    'status': None,
    'has_access': True,
    'trial_ends_at': None,
    'current_period_end': None,
    'cancel_at_period_end': False,
    'can_manage_billing': False,
    'can_resubscribe': False,
}


class SubscriptionStateTests(StripeMockMixin, TestCase):
    def get(self, user):
        return self.client.get(URL, **bearer(user))

    def data(self, user):
        response = self.get(user)
        self.assertEqual(response.status_code, 200)
        return response.json()['data']

    def test_the_route_name(self):
        self.assertEqual(reverse('billing:subscription'), URL)

    def test_the_whole_response_for_a_trialing_customer(self):
        user, _ = make_billed_customer(
            status='trialing', trial_end=TRIAL_END, current_period_end=TRIAL_END,
        )
        response = self.get(user)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            'success': True,
            'message': 'Success',
            'data': {
                'is_billed': True,
                'status': 'trialing',
                'has_access': True,
                'trial_ends_at': '2027-01-14T12:00:00Z',
                'current_period_end': '2027-01-14T12:00:00Z',
                'cancel_at_period_end': False,
                'can_manage_billing': True,
                'can_resubscribe': False,
            },
        })
        self.assertEqual(response['Cache-Control'], 'no-store')

    def test_an_active_customer_has_no_trial_end_even_if_one_is_stored(self):
        user, _ = make_billed_customer(
            status='active', trial_end=TRIAL_END, current_period_end=PERIOD_END, cancel_at_period_end=True,
        )
        data = self.data(user)
        self.assertEqual(data['status'], 'active')
        self.assertTrue(data['has_access'])
        self.assertIsNone(data['trial_ends_at'])
        self.assertEqual(data['current_period_end'], '2027-02-01T00:00:00Z')
        self.assertTrue(data['cancel_at_period_end'])

    def test_the_state_for_every_status(self):
        expected_access = {
            'trialing': True, 'active': True, 'past_due': False, 'unpaid': False, 'canceled': False,
            'incomplete': False, 'incomplete_expired': False, 'paused': False, '': False,
        }
        for status, access in expected_access.items():
            with self.subTest(status=status):
                user, _ = make_billed_customer(f'state-{status or "blank"}@example.com', status=status)
                data = self.data(user)
                self.assertTrue(data['is_billed'])
                self.assertEqual(data['status'], status or None)
                self.assertEqual(data['has_access'], access)

    def test_can_manage_billing_and_can_resubscribe_truth_table(self):
        cases = [
            # status, customer id, can_manage_billing, can_resubscribe
            ('canceled', 'cus_1', True, True),
            ('incomplete_expired', 'cus_1', True, True),
            ('past_due', 'cus_1', True, False),
            ('unpaid', 'cus_1', True, False),
            ('active', 'cus_1', True, False),
            ('trialing', 'cus_1', True, False),
            ('incomplete', 'cus_1', True, False),
            ('', 'cus_1', True, False),
            ('canceled', None, False, True),
            ('active', None, False, False),
            ('', None, False, False),
        ]
        for index, (status, customer_id, manage, resubscribe) in enumerate(cases):
            with self.subTest(status=status, customer=customer_id):
                unique_id = f'{customer_id}_{index}' if customer_id else None
                user, _ = make_billed_customer(f'tt{index}@example.com', status=status, customer_id=unique_id)
                data = self.data(user)
                self.assertEqual(data['can_manage_billing'], manage)
                self.assertEqual(data['can_resubscribe'], resubscribe)

    def test_not_billed_users_get_the_not_billed_state(self):
        exempt_tenant = Tenant.objects.create()
        exempt = make_user('exempt@example.com', tenant=exempt_tenant)
        Subscription.objects.create(
            tenant=exempt_tenant, billing_exempt=True, status='canceled', stripe_customer_id='cus_x',
        )
        no_row = make_user('norow@example.com', tenant=Tenant.objects.create())
        no_tenant = make_user('notenant@example.com')

        for name, user in (('exempt', exempt), ('no row', no_row), ('no tenant', no_tenant)):
            with self.subTest(user=name):
                self.assertEqual(self.data(user), NOT_BILLED)

    def test_it_reports_the_same_state_in_every_enforcement_mode(self):
        user, _ = make_billed_customer(status='past_due')
        results = []
        for mode in ('off', 'log', 'on'):
            with override_settings(BILLING_ENFORCEMENT=mode):
                results.append(self.data(user))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], results[2])

    def test_it_never_calls_stripe(self):
        user, _ = make_billed_customer(status='past_due')
        self.get(user)
        self.assertFalse(self.stripe.mock_calls)

    def test_it_is_not_subject_to_the_self_service_throttle(self):
        user, _ = make_billed_customer(status='active')
        statuses = [self.get(user).status_code for _ in range(25)]
        self.assertEqual(set(statuses), {200})

    def test_one_tenant_never_sees_anothers_state(self):
        alice, _ = make_billed_customer('alice@example.com', status='active', customer_id='cus_a')
        bob, _ = make_billed_customer('bob@example.com', status='canceled', customer_id='cus_b')
        self.assertEqual(self.data(alice)['status'], 'active')
        self.assertEqual(self.data(bob)['status'], 'canceled')

    def test_it_exposes_no_stripe_ids_or_addresses(self):
        user, _ = make_billed_customer(status='active', customer_id='cus_secret', billing_email='x@example.com')
        body = self.get(user).content.decode()
        for leaked in ('cus_secret', 'x@example.com', 'sub_', 'stripe_'):
            self.assertNotIn(leaked, body)

    def test_access_rules(self):
        self.assertEqual(self.client.get(URL).status_code, 401)
        admin = make_user('admin@example.com', role='admin')
        superuser = make_user('root@example.com', role=None, is_superuser=True)
        norole = make_user('norole@example.com', role=None)
        for user in (admin, superuser, norole):
            with self.subTest(user=user.email):
                self.assertEqual(self.get(user).status_code, 403)

    def test_it_is_read_only(self):
        user, _ = make_billed_customer()
        for method in ('post', 'put', 'patch', 'delete'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(URL, **bearer(user))
                self.assertEqual(response.status_code, 405)
        self.assertEqual(Subscription.objects.count(), 1)

    def test_it_works_for_a_locked_tenant(self):
        user, _ = make_billed_customer(status='canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(user).status_code, 200)
