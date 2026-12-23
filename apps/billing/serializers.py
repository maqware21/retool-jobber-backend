from rest_framework import serializers


class CheckoutSessionSerializer(serializers.Serializer):
    """Only the email is read; any other field in the body is ignored."""
    email = serializers.EmailField(max_length=255)

    def validate_email(self, value):
        return value.strip()
