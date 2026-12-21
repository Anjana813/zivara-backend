
import secrets
import logging
import hashlib

from datetime import timedelta

from django.utils import timezone
from django.core.mail import send_mail
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import transaction, IntegrityError
from django.shortcuts import get_object_or_404
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError


from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework.parsers import (
    MultiPartParser,
    FormParser,
    JSONParser,
)
from rest_framework_simplejwt.token_blacklist.models import (
    OutstandingToken,
    BlacklistedToken,
)

from .models import (
    User,
    OTPVerification,
    EmailChangeRequest,
    Address,
)

from .permissions import IsAdminUser

from .serializers import (
    RegistrationSerializer,
    OTPVerificationSerializer,
    LoginSerializer,
    LogoutSerializer,
    ForgotPasswordSerializer,
    PasswordResetOTPSerializer,
    ResetPasswordSerializer,
    ProfileSerializer,
    EditProfileSerializer,
    ChangePasswordSerializer,
    ChangeEmailSerializer,
    VerifyChangeEmailOTPSerializer,
    AddressSerializer,
    AdminLoginSerializer,
    CustomTokenRefreshSerializer,
    AdminForgotPasswordSerializer,
    AdminPasswordResetOTPSerializer,
    AdminResetPasswordSerializer,
    GoogleAuthSerializer,
    AdminGoogleAuthSerializer,
    GoogleLinkSerializer,
    GoogleRecoverySerializer,
)
from .rate_limits import AuthRateLimitedMixin
from .otp_security import issuance_attempts, otp_verification_error, OTPThrottled
from .google_auth import (
    GoogleOAuthConfigError,
    GoogleVerificationUnavailableError,
)

# Logger configuration

logger = logging.getLogger(__name__)


# OTP expiry configuration

OTP_EXPIRY_MINUTES = 2
CUSTOMER_OTP_RESEND_SECONDS = 60


class OTPDeliveryError(Exception):
    pass


def send_customer_otp_email(user, subject, otp):

    try:

        sent_count = send_mail(
            subject=subject,
            message=(
                f"Hello {user.full_name},\n\n"
                f"Your ZIVARA OTP is: {otp}\n\n"
                f"This OTP is valid for "
                f"{OTP_EXPIRY_MINUTES} minutes.\n"
                "Please do not share it with anyone."
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[user.email],
            fail_silently=False
        )

        if sent_count != 1:
            raise OTPDeliveryError()

    except Exception as error:

        logger.error("Customer OTP email delivery failed.")

        raise OTPDeliveryError() from error


# =========================================
# 1. REGISTRATION API
# =========================================

class RegistrationView(AuthRateLimitedMixin, generics.CreateAPIView):
    auth_rate_policy = "registration"

    serializer_class = RegistrationSerializer
    permission_classes = [AllowAny]

    def create(self, request, *args, **kwargs):

        serializer = self.get_serializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        try:

            with transaction.atomic():

                user = serializer.save()

                # Generate secure six-digit OTP

                otp = str(
                    secrets.randbelow(900000) + 100000
                )

                # Set OTP expiry

                expires_at = timezone.now() + timedelta(
                    minutes=OTP_EXPIRY_MINUTES
                )

                # Store hashed OTP only

                OTPVerification.objects.create(
                    user=user,
                    otp="",
                    otp_hash=make_password(otp),
                    purpose="registration",
                    expires_at=expires_at
                )

                # Send original OTP to customer email

                send_customer_otp_email(
                    user=user,
                    subject="ZIVARA - Email Verification OTP",
                    otp=otp
                )

        except OTPDeliveryError:

            return Response(
                {
                    "error": (
                        "Unable to send OTP. "
                        "Please try again."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        except IntegrityError:

            return Response(
                {
                    "email": [
                        "Unable to register. "
                        "Please check your email address."
                    ]
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        return Response(
            {
                "message": (
                    "Registration successful. "
                    "OTP has been sent to your email."
                ),
                "user_id": user.id,
                "email": user.email,
                "expires_at": expires_at.isoformat(),
            },
            status=status.HTTP_201_CREATED
        )


# =========================================
# 2. REGISTRATION OTP VERIFICATION API
# =========================================

class OTPVerificationView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "registration_verify"

    serializer_class = OTPVerificationSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        serializer.save()

        return Response(
            {
                "message": "Email verified successfully. Your account is now active."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 3. RESEND REGISTRATION OTP API
# =========================================

class ResendOTPView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "otp_resend"

    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        email = request.data.get("email")

        if not isinstance(email, str) or not email.strip():

            return Response(
                {"error": "Email is required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        email = email.strip()

        try:

            with transaction.atomic():

                # Lock customer

                user = (
                    User.objects
                    .select_for_update()
                    .filter(email__iexact=email)
                    .first()
                )

                if not user:

                    return Response(
                        {
                            "error":
                                "No account found with this email."
                        },
                        status=status.HTTP_404_NOT_FOUND
                    )

                if (
                    user.is_admin
                    or user.is_staff
                    or user.is_superuser
                ):

                    return Response(
                        {
                            "error":
                                "This account is not eligible."
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                if user.is_blocked:

                    return Response(
                        {
                            "error": (
                                "Your account has been blocked. "
                                "Please contact support."
                            )
                        },
                        status=status.HTTP_403_FORBIDDEN
                    )

                if user.is_active:

                    return Response(
                        {
                            "error":
                                "This account is already verified."
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # Retrieve latest OTP

                existing_otp = (
                    OTPVerification.objects.filter(
                        user=user,
                        purpose="registration"
                    )
                    .order_by("-created_at", "-pk")
                    .first()
                )

                # Preserve failed attempts across resends. The user row is locked.
                attempts = issuance_attempts(existing_otp)

                # Check resend cooldown

                if existing_otp:

                    resend_at = (
                        existing_otp.created_at
                        + timedelta(
                            seconds=CUSTOMER_OTP_RESEND_SECONDS
                        )
                    )

                    if timezone.now() < resend_at:

                        return Response(
                            {
                                "error": (
                                    "Please wait 60 seconds "
                                    "before requesting another OTP."
                                )
                            },
                            status=status.HTTP_429_TOO_MANY_REQUESTS
                        )

                # Invalidate previous OTPs

                OTPVerification.objects.filter(
                    user=user,
                    purpose="registration"
                ).delete()

                # Generate new OTP

                otp = str(
                    secrets.randbelow(900000) + 100000
                )

                expires_at = timezone.now() + timedelta(
                    minutes=OTP_EXPIRY_MINUTES
                )

                # Store hashed OTP

                OTPVerification.objects.create(
                    user=user,
                    otp="",
                    otp_hash=make_password(otp),
                    purpose="registration",
                    attempts=attempts,
                    expires_at=expires_at
                )

                # Send new OTP

                send_customer_otp_email(
                    user=user,
                    subject="ZIVARA - New Email Verification OTP",
                    otp=otp
                )

        except OTPDeliveryError:

            return Response(
                {
                    "error": (
                        "Unable to send OTP. "
                        "Please try again."
                    )
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        return Response(
            {
                "message": (
                    "A new OTP has been sent to your email."
                ),
                "expires_at": expires_at.isoformat(),
            },
            status=status.HTTP_200_OK
        )
# =========================================
# 4. LOGIN API
# =========================================

class LoginView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "login"

    serializer_class = LoginSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        return Response(
            serializer.validated_data,
            status=status.HTTP_200_OK
        )


class CustomTokenRefreshView(TokenRefreshView):

    serializer_class = CustomTokenRefreshSerializer


# ADMIN LOGIN VIEW

class AdminLoginView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "admin_login"

    serializer_class = AdminLoginSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)

        serializer.is_valid(raise_exception=True)

        return Response(
            {
                "message": "Admin login successful.",
                "access": serializer.validated_data["access"],
                "refresh": serializer.validated_data["refresh"],
            },
            status=status.HTTP_200_OK
        )


# GOOGLE OAUTH VIEWS

class GoogleAuthView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "google"

    serializer_class = GoogleAuthSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)

        try:
            serializer.is_valid(raise_exception=True)
        except (GoogleOAuthConfigError, GoogleVerificationUnavailableError) as error:
            return Response(
                {"detail": str(error)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            serializer.validated_data,
            status=status.HTTP_200_OK,
        )


class AdminGoogleAuthView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "google"

    serializer_class = AdminGoogleAuthSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)

        try:
            serializer.is_valid(raise_exception=True)
        except (GoogleOAuthConfigError, GoogleVerificationUnavailableError) as error:
            return Response(
                {"detail": str(error)},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            serializer.validated_data,
            status=status.HTTP_200_OK,
        )


class GoogleLinkView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "google_link"
    permission_classes = [IsAuthenticated]
    serializer_class = GoogleLinkSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except (GoogleOAuthConfigError, GoogleVerificationUnavailableError):
            return Response({"detail": "Google verification is unavailable."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({"message": "Google identity linked."})


class GoogleRecoveryView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "google"
    permission_classes = [AllowAny]
    serializer_class = GoogleRecoverySerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except (GoogleOAuthConfigError, GoogleVerificationUnavailableError):
            return Response({"detail": "Google verification is unavailable."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        refresh = LoginSerializer.get_token(serializer.validated_data)
        return Response({"access": str(refresh.access_token), "refresh": str(refresh), "is_new_user": False})



# PROTECTED ADMIN ACCESS VIEW

class AdminAccessView(generics.GenericAPIView):

    permission_classes = [IsAdminUser]

    def get(self, request, *args, **kwargs):

        return Response(
            {
                "message": "Admin access granted.",
                "id": request.user.id,
                "full_name": request.user.full_name,
                "email": request.user.email,
                "is_admin": request.user.is_admin,
            },
            status=status.HTTP_200_OK
        )

# =========================================
# 5. LOGOUT API
# =========================================

class LogoutView(generics.GenericAPIView):

    serializer_class = LogoutSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        return Response(
            {
                "message": "Logout successful. Refresh token has been blacklisted."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 6. FORGOT PASSWORD API
# =========================================

class ForgotPasswordView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "forgot"
    serializer_class = ForgotPasswordSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].strip().lower()
        expires_at = timezone.now() + timedelta(minutes=OTP_EXPIRY_MINUTES)
        generic_response = {
            "message": "If an eligible account exists, a password reset OTP will be sent.",
            "email": email,
            "expires_at": expires_at.isoformat(),
        }
        try:
            with transaction.atomic():
                user = User.objects.select_for_update().filter(email__iexact=email).first()
                if (not user or user.is_admin or user.is_staff or user.is_superuser
                        or user.is_blocked or not user.is_active):
                    return Response(generic_response)
                previous = OTPVerification.objects.filter(
                    user=user, purpose="password_reset"
                ).order_by("-created_at", "-pk").first()
                try:
                    attempts = issuance_attempts(previous)
                except OTPThrottled:
                    return Response(generic_response)
                if previous and timezone.now() < previous.created_at + timedelta(seconds=CUSTOMER_OTP_RESEND_SECONDS):
                    return Response(generic_response)
                OTPVerification.objects.filter(user=user, purpose="password_reset").delete()
                otp = str(secrets.randbelow(900000) + 100000)
                OTPVerification.objects.create(
                    user=user, otp="", otp_hash=make_password(otp), purpose="password_reset",
                    attempts=attempts, expires_at=expires_at,
                )
                send_customer_otp_email(user=user, subject="ZIVARA - Password Reset OTP", otp=otp)
        except OTPDeliveryError:
            # Keep the public response identical even when delivery fails.
            pass
        return Response(generic_response)


# =========================================
# 7. PASSWORD RESET OTP VERIFICATION API
# =========================================

class PasswordResetOTPView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "reset_verify"

    serializer_class = PasswordResetOTPSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Verify OTP and generate secure reset token
        result = serializer.save()

        response = Response(
            {
                "message": "Password reset OTP verified successfully.",
                "reset_token": result["reset_token"],
                "reset_token_expires_at": (
                    result["reset_token_expires_at"].isoformat()
                ),
            },
            status=status.HTTP_200_OK
        )

        # Prevent caching of sensitive reset token
        response["Cache-Control"] = "no-store"

        return response


# =========================================
# 8. RESET PASSWORD API
# =========================================

class ResetPasswordView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "reset"

    serializer_class = ResetPasswordSerializer
    permission_classes = [AllowAny]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Validate reset token, update password,
        # and invalidate used token
        serializer.save()

        return Response(
            {
                "message": "Password has been reset successfully. Please login with your new password."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 9. VIEW AND EDIT PROFILE API
# =========================================

class ProfileView(generics.RetrieveUpdateAPIView):

    permission_classes = [IsAuthenticated]

    parser_classes = [
        MultiPartParser,
        FormParser,
        JSONParser,
    ]

    http_method_names = [
        "get",
        "patch",
        "head",
        "options",
    ]

    def get_object(self):

        return self.request.user

    def get_serializer_class(self):

        if self.request.method == "PATCH":

            return EditProfileSerializer

        return ProfileSerializer


# =========================================
# 10. CHANGE PASSWORD API
# =========================================

class ChangePasswordView(generics.GenericAPIView):

    serializer_class = ChangePasswordSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):

        with transaction.atomic():

            # Lock the current user
            user = User.objects.select_for_update().get(
                pk=request.user.pk
            )

            # Recheck account status and session
            if (
                user.is_blocked
                or not user.is_active
                or request.auth.get("token_version") != user.token_version
            ):
                return Response(
                    {
                        "error": "Your session has expired. Please login again."
                    },
                    status=status.HTTP_401_UNAUTHORIZED
                )

            request.user = user

            serializer = self.get_serializer(
                data=request.data
            )

            serializer.is_valid(raise_exception=True)

            # Update password securely
            user.set_password(
                serializer.validated_data["new_password"]
            )

            # Revoke all existing JWT sessions
            user.token_version += 1

            user.save(
                update_fields=[
                    "password",
                    "token_version",
                    "updated_at",
                ]
            )

            # Blacklist existing refresh tokens
            outstanding_tokens = OutstandingToken.objects.filter(
                user=user
            )

            for token in outstanding_tokens:

                BlacklistedToken.objects.get_or_create(
                    token=token
                )

            # Invalidate pending email change requests
            EmailChangeRequest.objects.filter(
                user=user
            ).delete()

            # Invalidate previous password reset OTPs
            # and associated reset tokens
            OTPVerification.objects.filter(
                user=user,
                purpose="password_reset"
            ).delete()

        return Response(
            {
                "message": "Password changed successfully."
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 11. CHANGE EMAIL / RESEND EMAIL OTP API
# =========================================

class ChangeEmailView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "email_request"

    serializer_class = ChangeEmailSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):

        with transaction.atomic():

            # Lock the current user
            user = User.objects.select_for_update().get(
                pk=request.user.pk
            )

            request.user = user

            serializer = self.get_serializer(
                data=request.data
            )

            serializer.is_valid(raise_exception=True)

            new_email = serializer.validated_data["new_email"]

            # Check existing email change request
            existing_request = EmailChangeRequest.objects.filter(
                user=user
            ).first()

            attempts = issuance_attempts(existing_request)

            # Prevent repeated OTP requests within 60 seconds
            if existing_request:

                resend_at = (
                    existing_request.expires_at
                    - timedelta(minutes=1)
                )

                if timezone.now() < resend_at:

                    return Response(
                        {
                            "error": "Please wait 60 seconds before requesting another OTP."
                        },
                        status=status.HTTP_429_TOO_MANY_REQUESTS
                    )

            # Generate secure 6-digit OTP
            otp = str(secrets.randbelow(900000) + 100000)

            # Set OTP expiry to 2 minutes
            expires_at = timezone.now() + timedelta(
                minutes=OTP_EXPIRY_MINUTES
            )

            # Create or update email change request
            email_request, _ = (
                EmailChangeRequest.objects.update_or_create(
                    user=user,
                    defaults={
                        "new_email": new_email,
                        "otp_hash": make_password(otp),
                        "expires_at": expires_at,
                        "attempts": attempts,
                        "locked_until": None,
                    }
                )
            )

            request_hash = email_request.otp_hash

        # Send OTP to the new email address
        try:

            send_mail(
                subject="ZIVARA - Email Change Verification",
                message=(
                    f"Your email change verification OTP is {otp}.\n\n"
                    f"This OTP is valid for {OTP_EXPIRY_MINUTES} minutes.\n"
                    "Do not share this OTP with anyone."
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[new_email],
                fail_silently=False
            )

        except Exception:

            # Remove failed OTP request
            EmailChangeRequest.objects.filter(
                user=user, otp_hash=request_hash
            ).update(otp_hash="", expires_at=timezone.now())

            logger.exception(
                "Email change OTP delivery failed."
            )

            return Response(
                {
                    "error": "Unable to send OTP. Please try again."
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        return Response(
            {
                "message": "OTP has been sent to your new email address.",
                "new_email": new_email,
                "expires_at": expires_at.isoformat(),
            },
            status=status.HTTP_200_OK
        )


# =========================================
# 12. VERIFY CHANGE EMAIL OTP API
# =========================================

class VerifyChangeEmailOTPView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "email_verify"

    serializer_class = VerifyChangeEmailOTPSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        otp = serializer.validated_data["otp"]

        try:

            with transaction.atomic():

                # Lock the current user
                user = User.objects.select_for_update().get(
                    pk=request.user.pk
                )

                # Get pending email change request
                email_request = (
                    EmailChangeRequest.objects
                    .select_for_update()
                    .filter(user=user)
                    .first()
                )

                if not email_request:

                    return Response(
                        {
                            "error": "No pending email change request found."
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                error = otp_verification_error(email_request, otp)
                if error:
                    return Response(error.detail, status=error.status_code,
                                    headers={"Retry-After": str(error.wait)} if getattr(error, "wait", 0) else None)

                new_email = email_request.new_email

                # Recheck email availability
                if User.objects.filter(
                    email__iexact=new_email
                ).exclude(pk=user.pk).exists():

                    email_request.delete()

                    return Response(
                        {
                            "error": "This email address is already registered."
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # Store old email for security notification
                old_email = user.email

                # Update user's email address
                user.email = new_email

                user.save(
                    update_fields=["email", "updated_at"]
                )

                # Prevent OTP reuse
                email_request.delete()

                # Invalidate password reset requests
                # associated with the previous email
                OTPVerification.objects.filter(
                    user=user,
                    purpose="password_reset"
                ).delete()

        except IntegrityError:

            return Response(
                {
                    "error": "Unable to update email. The email may already be registered."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Notify the old email address
        try:

            send_mail(
                subject="ZIVARA - Email Address Changed",
                message=(
                    "Your ZIVARA account email address "
                    "has been successfully changed.\n\n"
                    "If you did not request this change, "
                    "please contact customer support immediately."
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[old_email],
                fail_silently=False
            )

        except Exception:

            logger.exception(
                "Email change notification delivery failed."
            )

        return Response(
            {
                "message": "Email address changed successfully.",
                "email": new_email,
            },
            status=status.HTTP_200_OK
        )
# =========================================
# 13. LIST AND ADD ADDRESS API
# =========================================

class AddressListCreateView(generics.ListCreateAPIView):

    serializer_class = AddressSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):

        return Address.objects.filter(
            user=self.request.user
        ).order_by(
            "-is_default",
            "-created_at"
        )


# =========================================
# 14. VIEW, EDIT AND DELETE ADDRESS API
# =========================================

class AddressDetailView(
    generics.RetrieveUpdateDestroyAPIView
):

    serializer_class = AddressSerializer
    permission_classes = [IsAuthenticated]

    http_method_names = [
        "get",
        "patch",
        "delete",
        "head",
        "options",
    ]

    def get_queryset(self):

        return Address.objects.filter(
            user=self.request.user
        )

    @transaction.atomic
    def perform_destroy(self, instance):

        user = User.objects.select_for_update().get(
            pk=self.request.user.pk
        )

        instance = get_object_or_404(
            Address.objects.select_for_update(),
            pk=instance.pk,
            user=user
        )

        was_default = instance.is_default

        instance.delete()

        # Assign another default address
        # if the deleted address was default

        if was_default:

            next_address = Address.objects.filter(
                user=user
            ).order_by(
                "-created_at",
                "-pk"
            ).first()

            if next_address:

                next_address.is_default = True

                next_address.save(
                    update_fields=[
                        "is_default",
                        "updated_at",
                    ]
                )


# =========================================
# 15. SET DEFAULT ADDRESS API
# =========================================

class SetDefaultAddressView(generics.GenericAPIView):

    serializer_class = AddressSerializer
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk, *args, **kwargs):

        with transaction.atomic():

            user = User.objects.select_for_update().get(
                pk=request.user.pk
            )

            address = get_object_or_404(
                Address.objects.select_for_update(),
                pk=pk,
                user=user
            )

            # Remove default status from other addresses

            Address.objects.filter(
                user=user,
                is_default=True
            ).exclude(
                pk=address.pk
            ).update(
                is_default=False,
                updated_at=timezone.now()
            )

            # Set selected address as default

            address.is_default = True

            address.save(
                update_fields=[
                    "is_default",
                    "updated_at",
                ]
            )

        return Response(
            {
                "message":
                    "Default address updated successfully.",

                "address":
                    self.get_serializer(address).data,
            },
            status=status.HTTP_200_OK
        )

# =========================================
# ADMIN PASSWORD RESET CONFIGURATION
# =========================================

ADMIN_RESET_PURPOSE = "admin_password_reset"
ADMIN_OTP_EXPIRY_MINUTES = 2
ADMIN_RESET_TOKEN_EXPIRY_MINUTES = 5
ADMIN_OTP_RESEND_SECONDS = 60


# =========================================
# ADMIN FORGOT PASSWORD API
# =========================================

class AdminForgotPasswordView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "admin_forgot"

    serializer_class = AdminForgotPasswordSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]

        generic_response = {
            "message": (
                "If an eligible admin account exists, "
                "a password reset OTP will be sent."
            ),
            "expires_in": 120,
            "resend_after": 60,
        }

        with transaction.atomic():

            user = User.objects.select_for_update().filter(
                email__iexact=email,
                is_admin=True,
                is_active=True,
                is_blocked=False
            ).first()

            if not user:
                return Response(
                    generic_response,
                    status=status.HTTP_200_OK
                )

            existing_otp = OTPVerification.objects.filter(
                user=user,
                purpose=ADMIN_RESET_PURPOSE
            ).order_by("-created_at").first()

            try:
                attempts = issuance_attempts(existing_otp)
            except OTPThrottled:
                return Response(generic_response, status=status.HTTP_200_OK)

            # Prevent repeated OTP requests
            if existing_otp:

                resend_at = (
                    existing_otp.created_at
                    + timedelta(seconds=ADMIN_OTP_RESEND_SECONDS)
                )

                if timezone.now() < resend_at:

                    return Response(
                        generic_response,
                        status=status.HTTP_200_OK
                    )

            # Invalidate previous OTPs and reset tokens
            OTPVerification.objects.filter(
                user=user,
                purpose=ADMIN_RESET_PURPOSE
            ).delete()

            # Generate secure 6-digit OTP
            otp = str(secrets.randbelow(900000) + 100000)

            expires_at = timezone.now() + timedelta(
                minutes=ADMIN_OTP_EXPIRY_MINUTES
            )

            # Store hashed OTP
            otp_record = OTPVerification.objects.create(
                user=user,
                otp="",
                otp_hash=make_password(otp),
                purpose=ADMIN_RESET_PURPOSE,
                attempts=attempts,
                expires_at=expires_at
            )

        # Send OTP to registered admin email
        try:

            sent_count = send_mail(
                subject="ZIVARA - Admin Password Reset OTP",
                message=(
                    f"Hello {user.full_name},\n\n"
                    f"Your admin password reset OTP is: {otp}\n\n"
                    "This OTP is valid for 2 minutes.\n"
                    "Do not share this OTP with anyone.\n\n"
                    "If you did not request a password reset, "
                    "please ignore this email."
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=False
            )

            if sent_count != 1:
                raise RuntimeError("OTP email delivery failed.")

        except Exception:

            OTPVerification.objects.filter(
                pk=otp_record.pk, is_verified=False
            ).update(otp_hash="", expires_at=timezone.now())

            logger.exception(
                "Admin password reset OTP delivery failed."
            )

        return Response(
            generic_response,
            status=status.HTTP_200_OK
        )


# =========================================
# ADMIN RESEND RESET OTP API
# =========================================

class AdminResendResetOTPView(AdminForgotPasswordView):

    pass


# =========================================
# ADMIN VERIFY RESET OTP API
# =========================================

class AdminPasswordResetOTPView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "admin_reset_verify"

    serializer_class = AdminPasswordResetOTPSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]
        otp = serializer.validated_data["otp"]

        with transaction.atomic():

            user = User.objects.select_for_update().filter(
                email__iexact=email,
                is_admin=True,
                is_active=True,
                is_blocked=False
            ).first()

            if not user:

                return Response(
                    {"error": "Invalid or expired OTP."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            otp_record = (
                OTPVerification.objects
                .select_for_update()
                .filter(
                    user=user,
                    purpose=ADMIN_RESET_PURPOSE
                )
                .order_by("-created_at")
                .first()
            )

            error = otp_verification_error(otp_record, otp)
            if error:
                return Response(error.detail, status=error.status_code,
                                headers={"Retry-After": str(error.wait)} if getattr(error, "wait", 0) else None)

            # Generate secure reset token
            reset_token = secrets.token_urlsafe(32)

            reset_token_hash = hashlib.sha256(
                reset_token.encode()
            ).hexdigest()

            reset_token_expires_at = (
                timezone.now()
                + timedelta(
                    minutes=ADMIN_RESET_TOKEN_EXPIRY_MINUTES
                )
            )

            # Mark OTP as verified
            otp_record.is_verified = True

            otp_record.reset_token_hash = reset_token_hash

            otp_record.reset_token_expires_at = (
                reset_token_expires_at
            )

            otp_record.otp_hash = None

            otp_record.save(
                update_fields=[
                    "is_verified",
                    "reset_token_hash",
                    "reset_token_expires_at",
                    "otp_hash",
                ]
            )

        response = Response(
            {
                "message": "Admin OTP verified successfully.",
                "reset_token": reset_token,
                "reset_token_expires_at": (
                    reset_token_expires_at.isoformat()
                ),
            },
            status=status.HTTP_200_OK
        )

        response["Cache-Control"] = "no-store"

        return response


# =========================================
# ADMIN RESET PASSWORD API
# =========================================

class AdminResetPasswordView(AuthRateLimitedMixin, generics.GenericAPIView):
    auth_rate_policy = "admin_reset"

    serializer_class = AdminResetPasswordSerializer
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]

        reset_token = serializer.validated_data["reset_token"]

        new_password = serializer.validated_data["new_password"]

        reset_token_hash = hashlib.sha256(
            reset_token.encode()
        ).hexdigest()

        with transaction.atomic():

            user = User.objects.select_for_update().filter(
                email__iexact=email,
                is_admin=True,
                is_active=True,
                is_blocked=False
            ).first()

            if not user:

                return Response(
                    {"error": "Invalid or expired reset token."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            otp_record = (
                OTPVerification.objects
                .select_for_update()
                .filter(
                    user=user,
                    purpose=ADMIN_RESET_PURPOSE,
                    is_verified=True,
                    reset_token_hash=reset_token_hash
                )
                .first()
            )

            # Validate reset token
            if (
                not otp_record
                or not otp_record.reset_token_expires_at
                or timezone.now() >= otp_record.reset_token_expires_at
            ):

                return Response(
                    {
                        "error": (
                            "Invalid, expired or already used "
                            "reset token."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Prevent using the current password
            if user.check_password(new_password):

                return Response(
                    {
                        "new_password": [
                            "New password must be different "
                            "from the current password."
                        ]
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Django password strength validation
            try:

                validate_password(
                    new_password,
                    user=user
                )

            except DjangoValidationError as error:

                return Response(
                    {
                        "new_password": list(error.messages)
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Update password securely
            user.set_password(new_password)

            # Revoke existing JWT sessions
            user.token_version += 1

            user.save(
                update_fields=[
                    "password",
                    "token_version",
                    "updated_at",
                ]
            )

            # Blacklist existing refresh tokens
            outstanding_tokens = OutstandingToken.objects.filter(
                user=user
            )

            for token in outstanding_tokens:

                BlacklistedToken.objects.get_or_create(
                    token=token
                )

            # Invalidate all pending password reset requests
            OTPVerification.objects.filter(
                user=user,
                purpose__in=[
                    ADMIN_RESET_PURPOSE,
                    "password_reset",
                ]
            ).delete()

            # Invalidate pending email change requests
            EmailChangeRequest.objects.filter(
                user=user
            ).delete()

        return Response(
            {
                "message": (
                    "Admin password reset successfully. "
                    "Please login with your new password."
                )
            },
            status=status.HTTP_200_OK
        )
