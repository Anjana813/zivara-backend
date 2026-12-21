from rest_framework_simplejwt.authentication import (
    JWTAuthentication,
)

from rest_framework.exceptions import AuthenticationFailed


class CustomJWTAuthentication(JWTAuthentication):

    def get_user(self, validated_token):

        user = super().get_user(validated_token)

        if user.is_blocked:
            raise AuthenticationFailed(
                "Your account has been blocked. Please contact support.",
                code="account_blocked"
            )

        if not user.is_active:
            raise AuthenticationFailed(
                "This account is not active."
            )

        if validated_token.get("token_version") != user.token_version:
            raise AuthenticationFailed(
                "Your session has expired. Please login again.",
                code="session_revoked"
            )

        return user