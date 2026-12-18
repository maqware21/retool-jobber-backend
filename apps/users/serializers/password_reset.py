from rest_framework import serializers


class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=255)

    def validate_email(self, value):
        return value.strip().lower()


class ResetPasswordSerializer(serializers.Serializer):
    # The view checks the link first and the password second, so a bad link
    # gets the same answer whatever the other fields hold. Nothing here may
    # reject a request, which is why every field is optional and may be blank.
    uid = serializers.CharField(required=False, allow_blank=True, default='')
    token = serializers.CharField(required=False, allow_blank=True, default='')
    new_password = serializers.CharField(write_only=True, required=False, allow_blank=True, default='')
