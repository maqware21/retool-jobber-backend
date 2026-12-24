from django.urls import path

from apps.billing.api.checkout import CheckoutSessionView, CheckoutStatusView
from apps.billing.api.self_service import PortalSessionView, ResubscribeSessionView
from apps.billing.api.subscription_state import SubscriptionStateView
from apps.billing.api.webhook import StripeWebhookView

app_name = 'billing'

urlpatterns = [
    # Public.
    path('checkout-session/', CheckoutSessionView.as_view(), name='checkout-session'),
    path('checkout-status/', CheckoutStatusView.as_view(), name='checkout-status'),
    # Signed-in customers.
    path('subscription/', SubscriptionStateView.as_view(), name='subscription'),
    path('portal-session/', PortalSessionView.as_view(), name='portal-session'),
    path('resubscribe-session/', ResubscribeSessionView.as_view(), name='resubscribe-session'),
    # Public; authenticated by the Stripe-Signature header.
    path('webhook/', StripeWebhookView.as_view(), name='webhook'),
]
