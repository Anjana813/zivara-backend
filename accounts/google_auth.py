import logging
import time

from django.conf import settings
from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

logger = logging.getLogger(__name__)

VALID_GOOGLE_ISSUERS = {
    "accounts.google.com",
    "https://accounts.google.com",
}


class GoogleOAuthConfigError(Exception):
    """Raised when Google OAuth backend settings are missing."""


class GoogleTokenVerificationError(Exception):
    """Raised when a Google ID token fails verification."""


class GoogleVerificationUnavailableError(Exception):
    """Raised when Google public keys cannot be reached."""


def verify_google_id_token(token: str) -> dict:
    """
    Verify a Google ID token's signature, issuer, audience, expiry, and email verification.

    Returns a normalized dict containing `email`, `full_name`, and `sub`.
    """
    client_id = getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if not client_id:
        logger.error("GOOGLE_OAUTH_CLIENT_ID is not configured.")
        raise GoogleOAuthConfigError(
            "Google authentication is not configured on the server."
        )

    if not isinstance(token, str) or not token.strip():
        raise GoogleTokenVerificationError("Google ID token is required.")

    try:
        id_info = google_id_token.verify_oauth2_token(
            token.strip(),
            google_requests.Request(),
            client_id,
        )
    except TransportError as error:
        logger.error("Failed to reach Google token verification certificates.")
        raise GoogleVerificationUnavailableError(
            "Unable to verify Google token at the moment. Please try again."
        ) from error
    except (ValueError, GoogleAuthError) as error:
        logger.warning("Google ID token verification failed.")
        raise GoogleTokenVerificationError(
            "Invalid or expired Google authentication token."
        ) from error

    if id_info.get("iss") not in VALID_GOOGLE_ISSUERS:
        raise GoogleTokenVerificationError("Invalid Google token issuer.")

    if id_info.get("aud") != client_id:
        raise GoogleTokenVerificationError("Invalid Google token audience.")

    expiry = id_info.get("exp")
    if not isinstance(expiry, (int, float)) or expiry <= time.time():
        raise GoogleTokenVerificationError("Google token has expired or is missing expiry.")

    subject = id_info.get("sub")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 255 or subject != subject.strip():
        raise GoogleTokenVerificationError("Google token is missing a valid subject.")

    if id_info.get("email_verified") is not True:
        raise GoogleTokenVerificationError(
            "Your Google account email is not verified."
        )

    email = (id_info.get("email") or "").strip().lower()
    if not email:
        raise GoogleTokenVerificationError(
            "Google account did not provide a valid email address."
        )

    full_name = (
        id_info.get("name")
        or f"{id_info.get('given_name', '')} {id_info.get('family_name', '')}"
    ).strip()

    if not full_name:
        full_name = email.split("@")[0]

    return {
        "email": email,
        "full_name": full_name[:150],
        "sub": subject,
        "email_authoritative": (email.endswith("@gmail.com") or
            bool(id_info.get("hd") and email.rsplit("@", 1)[-1] == str(id_info["hd"]).lower())),
    }
