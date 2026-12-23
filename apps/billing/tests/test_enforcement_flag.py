from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from helpers.billing_enforcement import (
    ALLOWED_MODES,
    get_enforcement_mode,
    parse_enforcement_mode,
)


class ParseEnforcementModeTests(SimpleTestCase):
    def test_valid_values(self):
        for value in ('off', 'log', 'on'):
            self.assertEqual(parse_enforcement_mode(value), value)

    def test_blank_and_none_mean_off(self):
        for value in (None, '', '   ', '\t'):
            with self.subTest(value=value):
                self.assertEqual(parse_enforcement_mode(value), 'off')

    def test_case_and_surrounding_spaces_are_ignored(self):
        for value, expected in (('ON', 'on'), (' Log ', 'log'), ('OFF', 'off'), ('  oN\n', 'on')):
            with self.subTest(value=value):
                self.assertEqual(parse_enforcement_mode(value), expected)

    def test_anything_else_raises_and_names_the_allowed_values(self):
        for value in ('true', 'false', '1', '0', 'yes', 'enforce', 'onn', 'off log'):
            with self.subTest(value=value):
                with self.assertRaises(ImproperlyConfigured) as caught:
                    parse_enforcement_mode(value)
                for mode in ALLOWED_MODES:
                    self.assertIn(mode, str(caught.exception))

    def test_the_error_message_does_not_echo_the_bad_value(self):
        with self.assertRaises(ImproperlyConfigured) as caught:
            parse_enforcement_mode('some-secret-looking-value')
        self.assertNotIn('some-secret-looking-value', str(caught.exception))


class GetEnforcementModeTests(SimpleTestCase):
    def test_it_reads_the_setting_at_call_time(self):
        for raw, expected in (('on', 'on'), (' LOG ', 'log'), ('', 'off'), (None, 'off')):
            with self.subTest(raw=raw), override_settings(BILLING_ENFORCEMENT=raw):
                self.assertEqual(get_enforcement_mode(), expected)

    def test_an_invalid_setting_raises(self):
        with override_settings(BILLING_ENFORCEMENT='maybe'):
            with self.assertRaises(ImproperlyConfigured):
                get_enforcement_mode()

    def test_the_loaded_setting_is_always_a_valid_mode(self):
        self.assertIn(settings.BILLING_ENFORCEMENT, ALLOWED_MODES)
