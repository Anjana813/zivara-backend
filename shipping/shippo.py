import requests

from django.conf import settings
from rest_framework.exceptions import APIException, ValidationError


class ShippoProviderUnavailable(APIException):
    status_code = 503
    default_detail = "Shippo tracking is temporarily unavailable."
    default_code = "shippo_unavailable"


class ShippoService:

    BASE_URL = "https://api.goshippo.com"

    TEST_TRACKING_NUMBERS = {
        "SHIPPO_PRE_TRANSIT",
        "SHIPPO_TRANSIT",
        "SHIPPO_DELIVERED",
        "SHIPPO_RETURNED",
        "SHIPPO_FAILURE",
        "SHIPPO_UNKNOWN",
    }

    def __init__(self):

        self.api_key = settings.SHIPPO_API_KEY

        if (
            settings.SHIPPING_PROVIDER != "shippo"
            or settings.SHIPPING_MODE != "test"
            or not self.api_key.startswith("shippo_test_")
        ):
            raise ShippoProviderUnavailable(
                "Only Shippo test mode is allowed."
            )

        self.headers = {
            "Authorization": f"ShippoToken {self.api_key}",
            "Content-Type": "application/json",
        }

    def request(self, endpoint):

        try:
            response = requests.get(
                f"{self.BASE_URL}/{endpoint.lstrip('/')}",
                headers=self.headers,
                timeout=15,
                allow_redirects=False
            )

            if response.status_code != 200:
                raise ShippoProviderUnavailable(
                    "Shippo API request failed."
                )

            return response.json()

        except (requests.RequestException, ValueError):

            raise ShippoProviderUnavailable(
                "Unable to connect to Shippo."
            )

    def get_carrier_accounts(self):

        return self.request("carrier_accounts/")

    def get_test_tracking(
        self,
        tracking_number="SHIPPO_TRANSIT"
    ):

        if tracking_number not in self.TEST_TRACKING_NUMBERS:

            raise ValidationError(
                "Invalid Shippo test tracking number."
            )

        return self.request(
            f"tracks/shippo/{tracking_number}/"
        )
