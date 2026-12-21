from django.urls import path
from config.private_views import PrivateProfilePhotoView

from .views import (
    GoogleLinkView,
    GoogleRecoveryView,
    RegistrationView,
    OTPVerificationView,
    ResendOTPView,
    LoginView,
    LogoutView,
    ForgotPasswordView,
    PasswordResetOTPView,
    ResetPasswordView,
    ProfileView,
    ChangePasswordView,
    ChangeEmailView,
    VerifyChangeEmailOTPView,
    AddressListCreateView,
    AddressDetailView,
    SetDefaultAddressView,
    AdminLoginView,
    AdminAccessView,
    CustomTokenRefreshView,
    AdminForgotPasswordView,
    AdminResendResetOTPView,
    AdminPasswordResetOTPView,
    AdminResetPasswordView,
    GoogleAuthView,
    AdminGoogleAuthView,
)


urlpatterns = [

    # CUSTOMER AUTHENTICATION

    path(
        "register/",
        RegistrationView.as_view(),
        name="register"
    ),

    path(
        "verify-otp/",
        OTPVerificationView.as_view(),
        name="verify_otp"
    ),

    path(
        "resend-otp/",
        ResendOTPView.as_view(),
        name="resend_otp"
    ),

    path(
        "login/",
        LoginView.as_view(),
        name="login"
    ),

    path(
        "google/",
        GoogleAuthView.as_view(),
        name="google_auth"
    ),
    path("google/link/", GoogleLinkView.as_view(), name="google_link"),
    path("google/recover/", GoogleRecoveryView.as_view(), name="google_recover"),

    path(
        "logout/",
        LogoutView.as_view(),
        name="logout"
    ),

    path(
        "token/refresh/",
        CustomTokenRefreshView.as_view(),
        name="token_refresh"
    ),

    # CUSTOMER PASSWORD RESET

    path(
        "forgot-password/",
        ForgotPasswordView.as_view(),
        name="forgot_password"
    ),

    path(
        "verify-reset-otp/",
        PasswordResetOTPView.as_view(),
        name="verify_reset_otp"
    ),

    path(
        "reset-password/",
        ResetPasswordView.as_view(),
        name="reset_password"
    ),

    # ADMIN AUTHENTICATION

    path(
        "admin/login/",
        AdminLoginView.as_view(),
        name="admin_login"
    ),

    path(
        "admin/google/",
        AdminGoogleAuthView.as_view(),
        name="admin_google_auth"
    ),

    path(
        "admin/access/",
        AdminAccessView.as_view(),
        name="admin_access"
    ),

    # ADMIN PASSWORD RESET

    path(
        "admin/forgot-password/",
        AdminForgotPasswordView.as_view(),
        name="admin_forgot_password"
    ),

    path(
        "admin/resend-reset-otp/",
        AdminResendResetOTPView.as_view(),
        name="admin_resend_reset_otp"
    ),

    path(
        "admin/verify-reset-otp/",
        AdminPasswordResetOTPView.as_view(),
        name="admin_verify_reset_otp"
    ),

    path(
        "admin/reset-password/",
        AdminResetPasswordView.as_view(),
        name="admin_reset_password"
    ),

    # CUSTOMER PROFILE MANAGEMENT

    path(
        "profile/",
        ProfileView.as_view(),
        name="profile"
    ),
    path("profile-photos/<int:user_id>/", PrivateProfilePhotoView.as_view(), name="private-profile-photo"),

    path(
        "change-password/",
        ChangePasswordView.as_view(),
        name="change_password"
    ),

    path(
        "change-email/",
        ChangeEmailView.as_view(),
        name="change_email"
    ),

    path(
        "verify-change-email-otp/",
        VerifyChangeEmailOTPView.as_view(),
        name="verify_change_email_otp"
    ),

    path(
        "resend-change-email-otp/",
        ChangeEmailView.as_view(),
        name="resend_change_email_otp"
    ),

    # ADDRESS MANAGEMENT

    path(
        "addresses/",
        AddressListCreateView.as_view(),
        name="address_list_create"
    ),

    path(
        "addresses/<int:pk>/",
        AddressDetailView.as_view(),
        name="address_detail"
    ),

    path(
        "addresses/<int:pk>/set-default/",
        SetDefaultAddressView.as_view(),
        name="set_default_address"
    ),
]
