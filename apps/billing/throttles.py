from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle


class BillingCheckoutThrottle(AnonRateThrottle):
    """Per client address; the rate is DEFAULT_THROTTLE_RATES['billing_checkout']."""
    scope = 'billing_checkout'


class BillingStatusThrottle(AnonRateThrottle):
    """Per client address; the rate is DEFAULT_THROTTLE_RATES['billing_status']."""
    scope = 'billing_status'


class BillingSelfServiceThrottle(SimpleRateThrottle):
    """Per signed-in user; the rate is DEFAULT_THROTTLE_RATES['billing_self_service']."""
    scope = 'billing_self_service'

    def get_cache_key(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': request.user.pk}
