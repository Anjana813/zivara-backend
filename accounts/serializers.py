import secrets
import hashlib
import re

from datetime import timedelta

from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, APIException

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from django.urls import reverse
from django.db import transaction, IntegrityError

from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer,
)

from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings

from rest_framework_simplejwt.token_blacklist.models import (
    OutstandingToken,
    BlacklistedToken,
)

from .models import (
    User,
    OTPVerification,
    Address,
    EmailChangeRequest,
)

from .otp_security import otp_verification_error

from .google_auth import (
    verify_google_id_token,
    GoogleTokenVerificationError,
)
from referrals.services import (
    ReferralError,
    finalize_staged_referral,
    invalidate_staged_referral,
    normalize_referral_code,
    stage_referral,
    validate_referral_code as validate_customer_referral_code,
)


RESET_TOKEN_EXPIRY_MINUTES = 5


# ==========================================
# COMMON MOBILE NUMBER VALIDATION
# ==========================================

def validate_indian_mobile(value):

    value = value.strip()

    if not re.fullmatch(r"[6-9][0-9]{9}", value):
        raise serializers.ValidationError(
            "Enter a valid 10-digit mobile number starting with 6, 7, 8 or 9."
        )

    return value


# ==========================================
# COMMON CUSTOMER OTP VERIFICATION
# ==========================================

def verify_customer_otp(otp_record, otp):
    # Return errors to the transaction wrapper so failed attempts are committed.
    return otp_verification_error(otp_record, otp)


class CommittedOTPVerificationMixin:
    def create(self, validated_data):
        with transaction.atomic():
            result = self.verify_locked(validated_data)
        if isinstance(result, APIException):
            raise result
        return result


# ==========================================
# REGISTRATION SERIALIZER
# ==========================================

class RegistrationSerializer(serializers.ModelSerializer):

    # Explicit declaration avoids ModelSerializer's email UniqueValidator,
    # which would expose account existence before the generic registration response.
    email = serializers.EmailField(required=True)

    phone = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=10
    )

    password = serializers.CharField(
        write_only=True,
        required=True
    )

    confirm_password = serializers.CharField(
        write_only=True,
        required=True
    )

    referral_code = serializers.CharField(
        write_only=True, required=False, allow_blank=True, max_length=20
    )

    class Meta:

        model = User

        fields = [
            "id",
            "full_name",
            "email",
            "phone",
            "password",
            "confirm_password",
            "referral_code",
        ]

    def validate_phone(self, value):

        return validate_indian_mobile(value)

    def validate_email(self, value):
        return value.strip().casefold()

    def validate_referral_code(self, value):
        if not value:
            return ""
        try:
            referral_code = validate_customer_referral_code(value)
            email = str(self.initial_data.get("email", "")).strip().casefold()
            if email and referral_code.user.email.strip().casefold() == email:
                raise ReferralError("Self-referral is not allowed.")
            return normalize_referral_code(value)
        except ReferralError:
            raise serializers.ValidationError("Invalid or unavailable referral code.")

    def validate(self, attrs):

        if attrs["password"] != attrs["confirm_password"]:
            raise serializers.ValidationError({
                "confirm_password": "Passwords do not match."
            })

        try:

            validate_password(attrs["password"])

        except DjangoValidationError as error:

            raise serializers.ValidationError({
                "password": list(error.messages)
            })

        return attrs

    @transaction.atomic
    def create(self, validated_data):

        validated_data.pop("confirm_password")

        password = validated_data.pop("password")
        referral_code = validated_data.pop("referral_code", "")

        user = User.objects.create_user(
            password=password,
            is_active=False,
            **validated_data
        )

        if referral_code:
            try:
                stage_referral(referred_user=user, code=referral_code)
            except ReferralError:
                raise serializers.ValidationError({
                    "referral_code": "Invalid or unavailable referral code."
                })

        return user


# ==========================================
# REGISTRATION OTP VERIFICATION
# ==========================================

class OTPVerificationSerializer(CommittedOTPVerificationMixin, serializers.Serializer):

    email = serializers.EmailField(required=True)

    otp = serializers.CharField(
        max_length=6,
        min_length=6,
        required=True,
        write_only=True
    )

    def validate_otp(self, value):

        if not re.fullmatch(r"[0-9]{6}", value):
            raise serializers.ValidationError(
                "Enter a valid 6-digit OTP."
            )

        return value

    def verify_locked(self, validated_data):

        email = validated_data["email"]
        otp = validated_data["otp"]

        # Lock the user

        user = (
            User.objects
            .select_for_update()
            .filter(email__iexact=email)
            .first()
        )

        if not user:
            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        if user.is_admin or user.is_staff or user.is_superuser:
            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        if user.is_blocked:
            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        if user.is_active:
            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        # Retrieve latest registration OTP

        otp_record = (
            OTPVerification.objects
            .select_for_update()
            .filter(
                user=user,
                purpose="registration"
            )
            .order_by("-created_at", "-pk")
            .first()
        )

        # Validate hashed OTP and expiry

        error = verify_customer_otp(otp_record, otp)
        if error:
            return error

        # Mark OTP as verified

        otp_record.is_verified = True

        # Remove OTP values after successful verification

        otp_record.otp = ""
        otp_record.otp_hash = None

        otp_record.save(
            update_fields=[
                "is_verified",
                "otp",
                "otp_hash",
            ]
        )

        # Activate customer account

        user.is_active = True

        user.save(
            update_fields=[
                "is_active",
                "updated_at",
            ]
        )

        finalize_staged_referral(referred_user=user)

        return user


# ==========================================
# CUSTOMER LOGIN SERIALIZER
# ==========================================

class LoginSerializer(TokenObtainPairSerializer):

    @classmethod
    def get_token(cls, user):

        if user.is_admin:
            raise AuthenticationFailed(
                "Please use the admin login page."
            )

        if user.is_blocked:
            raise AuthenticationFailed(
                "Your account has been blocked. Please contact support.",
                code="account_blocked"
            )

        if not user.is_active:
            raise AuthenticationFailed(
                "This account is not active."
            )

        token = super().get_token(user)

        token["token_version"] = user.token_version

        return token


# ==========================================
# ADMIN LOGIN SERIALIZER
# ==========================================

class AdminLoginSerializer(TokenObtainPairSerializer):

    @classmethod
    def get_token(cls, user):

        if not user.is_admin:
            raise AuthenticationFailed(
                "You are not authorized to access the admin panel."
            )

        if not user.is_active or user.is_blocked:
            raise AuthenticationFailed(
                "This admin account is not active."
            )

        token = super().get_token(user)

        token["token_version"] = user.token_version

        return token


# ==========================================
# GOOGLE OAUTH SERIALIZERS
# ==========================================

class GoogleAuthSerializer(serializers.Serializer):
    id_token = serializers.CharField(write_only=True)
    referral_code = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=20)

    def validate(self, attrs):
        from .google_identity import google_login_account
        try:
            claims = verify_google_id_token(attrs["id_token"])
        except GoogleTokenVerificationError as error:
            raise AuthenticationFailed(str(error))
        with transaction.atomic():
            user, is_new = google_login_account(claims)
            if is_new and attrs.get("referral_code"):
                try:
                    stage_referral(referred_user=user, code=attrs["referral_code"])
                    finalize_staged_referral(referred_user=user)
                except ReferralError:
                    raise serializers.ValidationError({"referral_code": "Invalid or unavailable referral code."})
        refresh = LoginSerializer.get_token(user)
        return {"access": str(refresh.access_token), "refresh": str(refresh), "is_new_user": is_new}


class AdminGoogleAuthSerializer(serializers.Serializer):
    id_token = serializers.CharField(write_only=True)

    def validate(self, attrs):
        from .google_identity import google_login_account
        try:
            claims = verify_google_id_token(attrs["id_token"])
        except GoogleTokenVerificationError as error:
            raise AuthenticationFailed(str(error))
        user, _ = google_login_account(claims, admin=True)
        refresh = AdminLoginSerializer.get_token(user)
        return {"message": "Admin login successful.", "access": str(refresh.access_token), "refresh": str(refresh)}


class GoogleLinkSerializer(serializers.Serializer):
    id_token = serializers.CharField(write_only=True)
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs):
        from .google_identity import link_google_account
        try:
            claims = verify_google_id_token(attrs["id_token"])
        except GoogleTokenVerificationError as error:
            raise AuthenticationFailed(str(error))
        return link_google_account(self.context["request"].user.pk, claims, attrs["password"])


class GoogleRecoverySerializer(serializers.Serializer):
    id_token = serializers.CharField(write_only=True)
    confirm_recovery = serializers.BooleanField()

    def validate(self, attrs):
        from .google_identity import recover_unverified_google_account
        if not attrs["confirm_recovery"]:
            raise serializers.ValidationError({"confirm_recovery": "Explicit recovery confirmation is required."})
        try:
            claims = verify_google_id_token(attrs["id_token"])
        except GoogleTokenVerificationError as error:
            raise AuthenticationFailed(str(error))
        return recover_unverified_google_account(claims)


# ==========================================
# LOGOUT SERIALIZER
# ==========================================

class LogoutSerializer(serializers.Serializer):

    refresh = serializers.CharField(required=True)

    def validate(self, attrs):

        refresh_token = attrs["refresh"]

        try:

            token = RefreshToken(refresh_token)

            token.blacklist()

        except TokenError:

            raise serializers.ValidationError({
                "refresh": "Invalid or expired refresh token."
            })

        return attrs


# ==========================================
# CUSTOM TOKEN REFRESH SERIALIZER
# ==========================================

class CustomTokenRefreshSerializer(TokenRefreshSerializer):

    def validate(self, attrs):

        refresh = self.token_class(attrs["refresh"])

        user_id = refresh.get(
            api_settings.USER_ID_CLAIM
        )

        if user_id is None:

            raise AuthenticationFailed(
                "Invalid refresh token."
            )

        with transaction.atomic():

            try:

                user = User.objects.select_for_update().get(
                    **{
                        api_settings.USER_ID_FIELD: user_id
                    }
                )

            except User.DoesNotExist:

                raise AuthenticationFailed(
                    "User account no longer exists."
                )

            if user.is_blocked:

                raise AuthenticationFailed(
                    "Your account has been blocked. Please contact support.",
                    code="account_blocked"
                )

            if not user.is_active:

                raise AuthenticationFailed(
                    "This account is not active."
                )

            if refresh.get("token_version") != user.token_version:

                raise AuthenticationFailed(
                    "Your session has expired. Please login again.",
                    code="session_revoked"
                )

            return super().validate(attrs)


# ==========================================
# FORGOT PASSWORD SERIALIZER
# ==========================================

class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)


# ==========================================
# PASSWORD RESET OTP VERIFICATION
# ==========================================

class PasswordResetOTPSerializer(CommittedOTPVerificationMixin, serializers.Serializer):

    email = serializers.EmailField(required=True)

    otp = serializers.CharField(
        max_length=6,
        min_length=6,
        required=True,
        write_only=True
    )

    def validate_otp(self, value):

        if not re.fullmatch(r"[0-9]{6}", value):

            raise serializers.ValidationError(
                "Enter a valid 6-digit OTP."
            )

        return value

    def verify_locked(self, validated_data):

        email = validated_data["email"]
        otp = validated_data["otp"]

        # Lock the customer

        user = (
            User.objects
            .select_for_update()
            .filter(email__iexact=email)
            .first()
        )

        if not user:

            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        if user.is_admin or user.is_staff or user.is_superuser:

            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        if user.is_blocked:

            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        if not user.is_active:

            raise serializers.ValidationError({
                "otp": "Invalid or expired verification code."
            })

        # Retrieve latest password reset OTP

        otp_record = (
            OTPVerification.objects
            .select_for_update()
            .filter(
                user=user,
                purpose="password_reset"
            )
            .order_by("-created_at", "-pk")
            .first()
        )

        # Validate hashed OTP and expiry

        error = verify_customer_otp(otp_record, otp)
        if error:
            return error

        # Generate secure reset token

        reset_token = secrets.token_urlsafe(32)

        # Hash reset token

        reset_token_hash = hashlib.sha256(
            reset_token.encode()
        ).hexdigest()

        # Reset token expiry

        reset_token_expires_at = (
            timezone.now()
            + timedelta(
                minutes=RESET_TOKEN_EXPIRY_MINUTES
            )
        )

        # Mark OTP as verified

        otp_record.is_verified = True

        # Remove verified OTP values

        otp_record.otp = ""
        otp_record.otp_hash = None

        # Save hashed reset token

        otp_record.reset_token_hash = reset_token_hash

        otp_record.reset_token_expires_at = (
            reset_token_expires_at
        )

        otp_record.save(
            update_fields=[
                "is_verified",
                "otp",
                "otp_hash",
                "reset_token_hash",
                "reset_token_expires_at",
            ]
        )

        # Return original reset token to frontend

        return {
            "user": user,
            "reset_token": reset_token,
            "reset_token_expires_at": reset_token_expires_at,
        }


# ==========================================
# RESET PASSWORD SERIALIZER
# ==========================================

class ResetPasswordSerializer(serializers.Serializer):

    email = serializers.EmailField(required=True)

    reset_token = serializers.CharField(
        write_only=True,
        required=True,
        max_length=128
    )

    new_password = serializers.CharField(
        write_only=True,
        required=True
    )

    confirm_password = serializers.CharField(
        write_only=True,
        required=True
    )

    def validate(self, attrs):

        if attrs["new_password"] != attrs["confirm_password"]:

            raise serializers.ValidationError({
                "confirm_password": "Passwords do not match."
            })

        try:

            user = User.objects.get(
                email__iexact=attrs["email"]
            )

        except User.DoesNotExist:

            raise serializers.ValidationError({
                "reset_token": "Invalid, expired or already used reset token."
            })

        if user.is_blocked:

            raise serializers.ValidationError({
                "reset_token": "Invalid, expired or already used reset token."
            })

        if not user.is_active:

            raise serializers.ValidationError({
                "reset_token": "Invalid, expired or already used reset token."
            })

        # Hash received reset token

        reset_token_hash = hashlib.sha256(
            attrs["reset_token"].encode()
        ).hexdigest()

        # Find verified password reset request

        otp_record = OTPVerification.objects.filter(
            user=user,
            purpose="password_reset",
            is_verified=True,
            reset_token_hash=reset_token_hash
        ).first()

        if not otp_record:

            raise serializers.ValidationError({
                "reset_token": "Invalid, expired or already used reset token."
            })

        # Validate reset token expiry

        if (
            not otp_record.reset_token_expires_at
            or timezone.now() >= otp_record.reset_token_expires_at
        ):

            raise serializers.ValidationError({
                "reset_token": "Invalid, expired or already used reset token."
            })

        try:

            validate_password(
                attrs["new_password"],
                user=user
            )

        except DjangoValidationError as error:

            raise serializers.ValidationError({
                "new_password": list(error.messages)
            })

        attrs["user"] = user

        attrs["otp_record"] = otp_record

        attrs["reset_token_hash"] = reset_token_hash

        return attrs

    @transaction.atomic
    def create(self, validated_data):

        user = User.objects.select_for_update().get(
            pk=validated_data["user"].pk
        )

        if user.is_admin or user.is_staff or user.is_superuser:

            raise serializers.ValidationError({
                "email": "This account is not eligible for customer password reset."
            })

        if user.is_blocked:

            raise serializers.ValidationError({
                "email": "Your account has been blocked. Please contact support."
            })

        if not user.is_active:

            raise serializers.ValidationError({
                "email": "This account is not active."
            })

        # Recheck reset token inside transaction

        otp_record = (
            OTPVerification.objects
            .select_for_update()
            .filter(
                pk=validated_data["otp_record"].pk,
                user=user,
                purpose="password_reset",
                is_verified=True,
                reset_token_hash=validated_data["reset_token_hash"]
            )
            .first()
        )

        if (
            not otp_record
            or not otp_record.reset_token_expires_at
            or timezone.now() >= otp_record.reset_token_expires_at
        ):

            raise serializers.ValidationError({
                "reset_token": "Invalid, expired or already used reset token."
            })

        # Update password securely

        user.set_password(
            validated_data["new_password"]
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

        # Blacklist all existing tracked refresh tokens

        outstanding_tokens = OutstandingToken.objects.filter(
            user=user
        )

        for token in outstanding_tokens:

            BlacklistedToken.objects.get_or_create(
                token=token
            )

        # Invalidate password reset OTPs and tokens

        OTPVerification.objects.filter(
            user=user,
            purpose="password_reset"
        ).delete()

        # Invalidate pending email change requests

        EmailChangeRequest.objects.filter(
            user=user
        ).delete()

        return user


# ==========================================
# PROFILE SERIALIZER
# ==========================================

class PrivateProfileImageField(serializers.ImageField):
    def to_representation(self, value):
        if not value or not value.name:
            return None
        return reverse("private-profile-photo", kwargs={"user_id": value.instance.pk})


class ProfileSerializer(serializers.ModelSerializer):
    profile_photo = PrivateProfileImageField(read_only=True)
    google_linked = serializers.SerializerMethodField()
    has_password = serializers.SerializerMethodField()

    def get_google_linked(self, user):
        return bool(user.google_subject)

    def get_has_password(self, user):
        return user.has_usable_password()

    class Meta:

        model = User

        fields = [
            "id",
            "full_name",
            "email",
            "phone",
            "profile_photo",
            "google_linked",
            "has_password",
            "created_at",
        ]

        read_only_fields = fields


# ==========================================
# EDIT PROFILE SERIALIZER
# ==========================================

class EditProfileSerializer(serializers.ModelSerializer):

    phone = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=10
    )

    profile_photo = PrivateProfileImageField(
        required=False,
        allow_null=True
    )

    remove_profile_photo = serializers.BooleanField(
        write_only=True,
        required=False,
        default=False
    )

    class Meta:

        model = User

        fields = [
            "id",
            "full_name",
            "email",
            "phone",
            "profile_photo",
            "created_at",
            "remove_profile_photo",
        ]

        read_only_fields = [
            "id",
            "email",
            "created_at",
        ]

    # Validate full name

    def validate_full_name(self, value):

        value = value.strip()

        if not value:

            raise serializers.ValidationError(
                "Full name cannot be empty."
            )

        return value

    # Validate mobile number

    def validate_phone(self, value):

        return validate_indian_mobile(value)

    # Validate profile photo

    def validate_profile_photo(self, value):

        if value is None:

            return value

        max_size = 5 * 1024 * 1024

        if value.size > max_size:

            raise serializers.ValidationError(
                "Profile photo must not exceed 5 MB."
            )

        allowed_formats = [
            "JPEG",
            "PNG",
        ]

        if value.image.format not in allowed_formats:

            raise serializers.ValidationError(
                "Only JPG and PNG images are allowed."
            )

        return value

    # Validate photo upload and removal

    def validate(self, attrs):

        if (
            attrs.get("remove_profile_photo")
            and attrs.get("profile_photo") is not None
        ):

            raise serializers.ValidationError({
                "profile_photo":
                    "Cannot upload and remove a photo at the same time."
            })

        return attrs

    # Update user profile

    @transaction.atomic
    def update(self, instance, validated_data):

        instance = User.objects.select_for_update().get(
            pk=instance.pk
        )

        remove_photo = validated_data.pop(
            "remove_profile_photo",
            False
        )

        old_photo = instance.profile_photo

        old_photo_name = old_photo.name

        storage = old_photo.storage

        if remove_photo:

            validated_data["profile_photo"] = None

        # Update submitted fields

        for field, value in validated_data.items():

            setattr(
                instance,
                field,
                value
            )

        instance.save(
            update_fields=[
                *validated_data.keys(),
                "updated_at",
            ]
        )

        # Delete old photo after database commit

        if (
            old_photo_name
            and old_photo_name != instance.profile_photo.name
        ):

            transaction.on_commit(
                lambda: storage.delete(old_photo_name),
                robust=True
            )

        return instance


# ==========================================
# CHANGE PASSWORD SERIALIZER
# ==========================================

class ChangePasswordSerializer(serializers.Serializer):

    current_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False
    )

    new_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False
    )

    confirm_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False
    )

    def validate(self, attrs):

        user = self.context["request"].user

        current_password = attrs["current_password"]

        new_password = attrs["new_password"]

        confirm_password = attrs["confirm_password"]

        # Validate current password

        if not user.check_password(current_password):

            raise serializers.ValidationError({
                "current_password": "Current password is incorrect."
            })

        # Validate password matching

        if new_password != confirm_password:

            raise serializers.ValidationError({
                "confirm_password": "Passwords do not match."
            })

        # Prevent reusing current password

        if user.check_password(new_password):

            raise serializers.ValidationError({
                "new_password": "New password must be different from current password."
            })

        # Validate password strength

        try:

            validate_password(
                new_password,
                user=user
            )

        except DjangoValidationError as error:

            raise serializers.ValidationError({
                "new_password": list(error.messages)
            })

        return attrs


# ==========================================
# CHANGE EMAIL SERIALIZER
# ==========================================

class ChangeEmailSerializer(serializers.Serializer):

    new_email = serializers.EmailField()

    current_password = serializers.CharField(
        write_only=True,
        trim_whitespace=False
    )

    def validate(self, attrs):

        user = self.context["request"].user

        new_email = attrs["new_email"].strip().lower()

        current_password = attrs["current_password"]

        # Validate current password

        if not user.check_password(current_password):

            raise serializers.ValidationError({
                "current_password": "Current password is incorrect."
            })

        # Prevent using current email

        if new_email == user.email.lower():

            raise serializers.ValidationError({
                "new_email": "New email must be different from current email."
            })

        # Check email availability

        if User.objects.filter(
            email__iexact=new_email
        ).exclude(
            pk=user.pk
        ).exists():

            raise serializers.ValidationError({
                "new_email": "This email address is already registered."
            })

        attrs["new_email"] = new_email

        return attrs


# ==========================================
# VERIFY CHANGE EMAIL OTP SERIALIZER
# ==========================================

class VerifyChangeEmailOTPSerializer(serializers.Serializer):

    otp = serializers.CharField(
        min_length=6,
        max_length=6,
        trim_whitespace=True
    )

    def validate_otp(self, value):

        if not value.isascii() or not value.isdigit():

            raise serializers.ValidationError(
                "Enter a valid 6-digit OTP."
            )

        return value


# ==========================================
# ADDRESS MANAGEMENT SERIALIZER
# ==========================================

class AddressSerializer(serializers.ModelSerializer):

    class Meta:

        model = Address

        fields = [
            "id",
            "full_name",
            "mobile",
            "street_address",
            "city",
            "state",
            "postal_code",
            "is_default",
            "created_at",
            "updated_at",
        ]

        read_only_fields = [
            "id",
            "created_at",
            "updated_at",
        ]

        extra_kwargs = {

            "city": {
                "required": True,
                "allow_blank": False,
            },

            "state": {
                "required": True,
                "allow_blank": False,
            },

            "postal_code": {
                "required": True,
                "allow_blank": False,
            },

        }

    # Validate mobile number

    def validate_mobile(self, value):

        return validate_indian_mobile(value)

    # Validate postal code

    def validate_postal_code(self, value):

        value = value.strip()

        if (
            len(value) != 6
            or not value.isascii()
            or not value.isdigit()
            or value.startswith("0")
        ):

            raise serializers.ValidationError(
                "Enter a valid 6-digit PIN code."
            )

        return value

    # Create address

    @transaction.atomic
    def create(self, validated_data):

        user = User.objects.select_for_update().get(
            pk=self.context["request"].user.pk
        )

        addresses = Address.objects.filter(
            user=user
        )

        # Automatically make first address default

        if not addresses.exists():

            validated_data["is_default"] = True

        # Remove previous default address

        if validated_data.get("is_default", False):

            addresses.filter(
                is_default=True
            ).update(
                is_default=False,
                updated_at=timezone.now()
            )

        return Address.objects.create(
            user=user,
            **validated_data
        )

    # Update address

    @transaction.atomic
    def update(self, instance, validated_data):

        user = User.objects.select_for_update().get(
            pk=self.context["request"].user.pk
        )

        instance = (
            Address.objects
            .select_for_update()
            .filter(
                pk=instance.pk,
                user=user
            )
            .first()
        )

        if instance is None:

            raise serializers.ValidationError(
                "Address no longer exists."
            )

        # Prevent removing default status directly

        if (
            instance.is_default
            and validated_data.get("is_default") is False
        ):

            raise serializers.ValidationError({
                "is_default":
                    "Set another address as default first."
            })

        # Remove default status from other addresses

        if validated_data.get("is_default") is True:

            Address.objects.filter(
                user=user,
                is_default=True
            ).exclude(
                pk=instance.pk
            ).update(
                is_default=False,
                updated_at=timezone.now()
            )

        return super().update(
            instance,
            validated_data
        )


# ==========================================
# ADMIN FORGOT PASSWORD SERIALIZER
# ==========================================

class AdminForgotPasswordSerializer(serializers.Serializer):

    email = serializers.EmailField(required=True)


# ==========================================
# ADMIN PASSWORD RESET OTP SERIALIZER
# ==========================================

class AdminPasswordResetOTPSerializer(serializers.Serializer):

    email = serializers.EmailField(required=True)

    otp = serializers.CharField(
        min_length=6,
        max_length=6,
        required=True,
        write_only=True
    )

    def validate_otp(self, value):

        if not re.fullmatch(r"[0-9]{6}", value):

            raise serializers.ValidationError(
                "Enter a valid 6-digit OTP."
            )

        return value


# ==========================================
# ADMIN RESET PASSWORD SERIALIZER
# ==========================================

class AdminResetPasswordSerializer(serializers.Serializer):

    email = serializers.EmailField(required=True)

    reset_token = serializers.CharField(
        required=True,
        write_only=True,
        max_length=128
    )

    new_password = serializers.CharField(
        required=True,
        write_only=True,
        trim_whitespace=False,
        max_length=128
    )

    confirm_password = serializers.CharField(
        required=True,
        write_only=True,
        trim_whitespace=False,
        max_length=128
    )

    def validate(self, attrs):

        if attrs["new_password"] != attrs["confirm_password"]:

            raise serializers.ValidationError({
                "confirm_password": "Passwords do not match."
            })

        return attrs
