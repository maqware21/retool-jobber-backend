"""
The BILLING_ENFORCEMENT flag.

  off  no billing check and no database query
  log  the check runs; a request that would be blocked is allowed and logged
  on   a request from a tenant without access is blocked

This module imports nothing from the apps, so settings can use it at startup.
"""
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

MODE_OFF = 'off'
MODE_LOG = 'log'
MODE_ON = 'on'
ALLOWED_MODES = (MODE_OFF, MODE_LOG, MODE_ON)


def parse_enforcement_mode(value):
    """
    Normalise a raw flag value to 'off', 'log' or 'on'. None and blank mean
    'off'; case and surrounding spaces are ignored; anything else raises
    ImproperlyConfigured.
    """
    if value is None:
        return MODE_OFF
    normalised = str(value).strip().lower()
    if not normalised:
        return MODE_OFF
    if normalised not in ALLOWED_MODES:
        raise ImproperlyConfigured(
            "BILLING_ENFORCEMENT must be one of: %s (or blank for off)." % ', '.join(ALLOWED_MODES)
        )
    return normalised


def get_enforcement_mode():
    """The current mode, read from settings at call time."""
    return parse_enforcement_mode(getattr(settings, 'BILLING_ENFORCEMENT', ''))
