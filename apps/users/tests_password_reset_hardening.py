import hashlib
from unittest import mock

from django.core import mail
from django.core.cache import cache, caches
from django.core.cache.backends import locmem
from django.test import TestCase, override_settings
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.billing.tests.support import SyncBackgroundMixin
from apps.users.services.password_reset import revoke_refresh_tokens
from apps.users.tests_password_reset import EMAIL, STRONG, make_link_parts, make_user


class ResetPasswordLinkBeforePasswordTests(TestCase):
    url = '/v1/reset-password/'

    def setUp(self):
        cache.clear()

    def post(self, body):
        return self.client.post(self.url, body, content_type='application/json')

    def test_a_bad_link_with_a_weak_password_gets_the_generic_body(self):
        user = make_user()
        uid, _ = make_link_parts(user)
        reference = self.post({'uid': uid, 'token': 'bad-token', 'new_password': STRONG})
        self.assertEqual(reference.status_code, 400)

        links = {
            'bad token': {'uid': uid, 'token': 'bad-token'},
            'unknown uid': {'uid': urlsafe_base64_encode(force_bytes(999999)), 'token': 'bad-token'},
            'no link at all': {},
        }
        for weak in ('Sh0rt', 'alllowercase1', 'ALLUPPERCASE1', 'NoDigitsHere', ''):
            for name, link in links.items():
                with self.subTest(password=weak, link=name):
                    response = self.post({**link, 'new_password': weak})
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.content, reference.content)

    def test_a_bad_link_with_no_password_field_gets_the_generic_body(self):
        reference = self.post({'uid': '', 'token': '', 'new_password': STRONG})
        self.assertEqual(self.post({'uid': 'x', 'token': 'y'}).content, reference.content)
        self.assertEqual(self.post({}).content, reference.content)

    def test_a_weak_password_with_a_valid_link_is_rejected_and_the_link_survives(self):
        user = make_user()
        uid, token = make_link_parts(user)

        weak = self.post({'uid': uid, 'token': token, 'new_password': 'weak'})
        generic = self.post({'uid': uid, 'token': 'bad-token', 'new_password': 'weak'})

        self.assertEqual(weak.status_code, 400)
        self.assertNotEqual(weak.content, generic.content)
        self.assertEqual(self.post({'uid': uid, 'token': token, 'new_password': STRONG}).status_code, 200)

    def test_a_valid_link_with_no_password_is_rejected_as_weak(self):
        user = make_user()
        uid, token = make_link_parts(user)
        response = self.post({'uid': uid, 'token': token})
        self.assertEqual(response.status_code, 400)
        self.assertNotEqual(response.content, self.post({'uid': uid, 'token': 'bad'}).content)


class ResetPasswordRevokesSessionsTests(TestCase):
    url = '/v1/reset-password/'

    def setUp(self):
        cache.clear()

    def login(self, email, password):
        response = self.client.post(
            '/v1/login/', {'email': email, 'password': password}, content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        return response.json()['data']['token']['refresh']

    def refresh(self, token):
        return self.client.post('/v1/token/refresh/', {'refresh': token}, content_type='application/json')

    def reset(self, user, password=STRONG):
        uid, token = make_link_parts(user)
        return self.client.post(
            self.url, {'uid': uid, 'token': token, 'new_password': password},
            content_type='application/json',
        )

    def test_old_refresh_tokens_are_rejected_after_a_reset(self):
        user = make_user()
        old_tokens = [self.login(EMAIL, 'OldPassw0rd'), self.login(EMAIL, 'OldPassw0rd')]
        self.assertEqual(OutstandingToken.objects.filter(user=user).count(), 2)

        self.assertEqual(self.reset(user).status_code, 200)

        for token in old_tokens:
            self.assertEqual(self.refresh(token).status_code, 401)
        self.assertEqual(
            BlacklistedToken.objects.filter(token__user=user).count(),
            OutstandingToken.objects.filter(user=user).count(),
        )

    def test_a_token_that_was_already_rotated_is_rejected_too(self):
        user = make_user()
        rotated = self.refresh(self.login(EMAIL, 'OldPassw0rd')).json()['refresh']

        self.reset(user)

        self.assertEqual(self.refresh(rotated).status_code, 401)

    def test_another_users_refresh_token_still_works(self):
        user = make_user()
        make_user('other@example.com', password='OtherPassw0rd')
        mine = self.login(EMAIL, 'OldPassw0rd')
        theirs = self.login('other@example.com', 'OtherPassw0rd')

        self.reset(user)

        self.assertEqual(self.refresh(mine).status_code, 401)
        self.assertEqual(self.refresh(theirs).status_code, 200)

    def test_logging_in_with_the_new_password_works_after_a_reset(self):
        user = make_user()
        self.login(EMAIL, 'OldPassw0rd')
        self.reset(user)

        new_refresh = self.login(EMAIL, STRONG)

        self.assertEqual(self.refresh(new_refresh).status_code, 200)
        old = self.client.post(
            '/v1/login/', {'email': EMAIL, 'password': 'OldPassw0rd'}, content_type='application/json',
        )
        self.assertEqual(old.status_code, 400)

    def test_a_user_with_no_tokens_resets_fine(self):
        user = make_user(password=None)
        self.assertEqual(self.reset(user).status_code, 200)
        self.assertEqual(BlacklistedToken.objects.count(), 0)

    def test_a_rejected_reset_revokes_nothing(self):
        user = make_user()
        token = self.login(EMAIL, 'OldPassw0rd')
        uid, link_token = make_link_parts(user)

        weak = self.client.post(
            self.url, {'uid': uid, 'token': link_token, 'new_password': 'weak'},
            content_type='application/json',
        )
        bad_link = self.client.post(
            self.url, {'uid': uid, 'token': 'bad', 'new_password': STRONG}, content_type='application/json',
        )

        self.assertEqual((weak.status_code, bad_link.status_code), (400, 400))
        self.assertEqual(BlacklistedToken.objects.count(), 0)
        self.assertEqual(self.refresh(token).status_code, 200)

    def test_revoking_is_repeatable(self):
        user = make_user()
        self.login(EMAIL, 'OldPassw0rd')

        revoke_refresh_tokens(user)
        first = BlacklistedToken.objects.count()
        revoke_refresh_tokens(user)

        self.assertEqual(first, 1)
        self.assertEqual(BlacklistedToken.objects.count(), first)

    def test_the_password_change_is_undone_if_revoking_fails(self):
        user = make_user()
        token = self.login(EMAIL, 'OldPassw0rd')

        with mock.patch('apps.users.api.login.revoke_refresh_tokens', side_effect=RuntimeError('boom')):
            response = self.reset(user)

        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertTrue(user.check_password('OldPassw0rd'))
        self.assertEqual(self.refresh(token).status_code, 200)


@override_settings(APP_BASE_URL='https://app.example.test')
class ForgotPasswordPerAddressTests(SyncBackgroundMixin, TestCase):
    url = '/v1/forgot-password/'

    def setUp(self):
        cache.clear()
        mail.outbox = []
        self._ip = 0

    def post(self, email):
        # A new client address each time keeps the per-IP throttle out of the way.
        self._ip += 1
        return self.client.post(
            self.url, {'email': email}, content_type='application/json',
            HTTP_X_FORWARDED_FOR=f'198.51.100.{self._ip}',
        )

    def test_the_fourth_request_sends_nothing_and_looks_the_same(self):
        make_user()

        responses = [self.post(EMAIL) for _ in range(5)]

        self.assertEqual([r.status_code for r in responses], [200] * 5)
        self.assertEqual(len({r.content for r in responses}), 1)
        self.assertEqual(len(mail.outbox), 3)

    def test_the_suppressed_response_matches_one_for_an_unknown_address(self):
        make_user()
        for _ in range(3):
            self.post(EMAIL)
        suppressed = self.post(EMAIL)
        unknown = self.post('nobody@example.com')
        self.assertEqual(suppressed.status_code, unknown.status_code)
        self.assertEqual(suppressed.content, unknown.content)

    def test_the_count_is_per_address(self):
        make_user()
        make_user('other@example.com')
        for _ in range(4):
            self.post(EMAIL)
        self.assertEqual(len(mail.outbox), 3)

        self.post('other@example.com')

        self.assertEqual(len(mail.outbox), 4)
        self.assertEqual(mail.outbox[-1].to, ['other@example.com'])

    def test_the_count_ignores_letter_case(self):
        make_user()
        for address in (EMAIL, EMAIL.upper(), 'Ada.Lovelace@Example.com', EMAIL.title()):
            self.post(address)
        self.assertEqual(len(mail.outbox), 3)

    def test_requests_for_unknown_addresses_are_counted_too(self):
        for _ in range(4):
            self.post('nobody@example.com')
        # The account appears afterwards, but the address is already over its limit.
        make_user('nobody@example.com')
        self.post('nobody@example.com')
        self.assertEqual(len(mail.outbox), 0)

    def test_the_limit_lifts_after_the_window(self):
        make_user()
        for _ in range(4):
            self.post(EMAIL)
        self.assertEqual(len(mail.outbox), 3)

        real_time = locmem.time.time
        with mock.patch.object(locmem.time, 'time', side_effect=lambda: real_time() + 3601):
            self.post(EMAIL)

        self.assertEqual(len(mail.outbox), 4)

    def test_the_cache_key_is_a_sha256_of_the_lowercased_address(self):
        make_user()
        for address in (EMAIL, EMAIL.upper()):
            self.post(address)

        digest = hashlib.sha256(EMAIL.encode()).hexdigest()
        self.assertEqual(cache.get(f'forgot-password-address:{digest}'), 2)

    def test_no_cache_key_contains_the_address(self):
        make_user()
        self.post(EMAIL)
        self.post('Someone.Else@Example.com')

        keys = list(caches['default']._cache.keys())

        self.assertTrue(any('forgot-password-address:' in key for key in keys))
        for key in keys:
            for fragment in ('ada.lovelace', 'example.com', 'someone.else', '@'):
                self.assertNotIn(fragment, key.lower())
