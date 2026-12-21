
from django.db import models
from config.private_media import PrivateImageStorage
from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
)


class UserManager(BaseUserManager):

    def create_user(self, email, full_name, password=None, **extra_fields):
        if not email:
            raise ValueError("Email is required")

        email = self.normalize_email(email)

        user = self.model(
            email=email,
            full_name=full_name,
            **extra_fields
        )

        user.set_password(password)
        user.save(using=self._db)

        return user

    def create_superuser(self, email, full_name, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_admin", True)
        extra_fields.setdefault("is_active", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True")

        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True")

        if extra_fields.get("is_admin") is not True:
            raise ValueError("Superuser must have is_admin=True")

        return self.create_user(
            email,
            full_name,
            password,
            **extra_fields
        )


class User(AbstractBaseUser, PermissionsMixin):

    full_name = models.CharField(max_length=150)
    email = models.EmailField(unique=True)
    google_subject = models.CharField(max_length=255, unique=True, null=True, blank=True, editable=False)
    phone = models.CharField(max_length=20, blank=True)

    profile_photo = models.ImageField(
        upload_to="profile_photos/",
        storage=PrivateImageStorage("profile_photos"),
        blank=True,
        null=True
    )

    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    is_admin = models.BooleanField(default=False)

    # Customer block/unblock status
    is_blocked = models.BooleanField(default=False)
    token_version = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["full_name"]

    class Meta:
        db_table = "users"
        constraints = [models.UniqueConstraint(models.functions.Lower("email"), name="unique_user_email_lower")]

    def __str__(self):
        return self.email


class Address(models.Model):

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="addresses"
    )

    full_name = models.CharField(max_length=150)
    mobile = models.CharField(max_length=20)

    street_address = models.TextField()
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)

    is_default = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "addresses"

        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(is_default=True),
                name="unique_default_address_per_user"
            )
        ]

    def __str__(self):
        return f"{self.full_name} - {self.city}"


class OTPVerification(models.Model):

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="otp_verifications"
    )

    otp = models.CharField(
        max_length=6,
        blank=True
    )

    # Secure hashed OTP for admin password reset
    otp_hash = models.CharField(
        max_length=128,
        blank=True,
        null=True
    )

    purpose = models.CharField(max_length=30)

    # Number of failed OTP verification attempts
    attempts = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    expires_at = models.DateTimeField()

    is_verified = models.BooleanField(default=False)

    # Secure password reset token
    reset_token_hash = models.CharField(
        max_length=64,
        blank=True,
        null=True
    )

    # Password reset token expiry
    reset_token_expires_at = models.DateTimeField(
        blank=True,
        null=True
    )

    class Meta:
        db_table = "otp_verifications"

    def __str__(self):
        return f"{self.user.email} - {self.purpose}"

class EmailChangeRequest(models.Model):

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="email_change_request"
    )

    new_email = models.EmailField()

    otp_hash = models.CharField(max_length=128)

    expires_at = models.DateTimeField()

    attempts = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.email} -> {self.new_email}"


class AuthRateLimit(models.Model):
    """Shared, expiring counters. Keys are HMACs, never raw identifiers."""
    key = models.CharField(max_length=64, primary_key=True)
    hits = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "auth_rate_limits"
