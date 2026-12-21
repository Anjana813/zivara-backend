from io import BytesIO
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import SimpleTestCase, override_settings
from PIL import Image
from rest_framework.test import APITestCase

from accounts.models import User
from config.private_media import (
    PrivateImageStorage, PrivateImageUnavailable, delete_private_asset, private_identity, private_image_response,
)
from orders.models import Order, ReturnRequest, ReturnImage


def photo():
    output = BytesIO()
    Image.new("RGB", (8, 8), "green").save(output, "PNG")
    return SimpleUploadedFile("photo.png", output.getvalue(), content_type="image/png")


CLOUD = dict(CLOUDINARY_PRIVATE_MEDIA_ENABLED=True, CLOUDINARY_CLOUD_NAME="test-cloud",
             CLOUDINARY_API_KEY="test-key", CLOUDINARY_API_SECRET="test-secret")


class PrivateStorageTests(SimpleTestCase):
    @override_settings(**CLOUD)
    @patch("config.private_media.cloudinary.uploader.destroy")
    @patch("orders.models.ReturnImage.objects.filter")
    @patch("accounts.models.User.objects.filter")
    def test_shared_assets_are_not_deleted(self, user_filter, return_filter, destroy):
        name = "cloudinary-private/zivara/profile_photos/" + "a" * 32 + ".png"
        user_filter.return_value.exists.return_value = True
        delete_private_asset(name)
        destroy.assert_not_called()
        user_filter.return_value.exists.return_value = False
        return_filter.return_value.exists.return_value = True
        delete_private_asset(name)
        destroy.assert_not_called()
        return_filter.return_value.exists.return_value = False
        destroy.return_value = {"result": "ok"}
        delete_private_asset(name)
        self.assertEqual(destroy.call_args.kwargs["type"], "authenticated")

    @override_settings(**CLOUD)
    @patch("config.private_media.cloudinary.uploader.upload")
    def test_upload_requires_authenticated_type_and_unique_identity(self, upload):
        upload.side_effect = lambda content, **kw: {
            "public_id": kw["public_id"], "type": "authenticated", "resource_type": "image", "format": "png",
        }
        names = []
        for namespace in ("profile_photos", "return_evidence"):
            storage = PrivateImageStorage(namespace)
            name = storage.save("image.png", ContentFile(b"image"))
            names.append(name)
            self.assertIsNotNone(private_identity(name, namespace))
            self.assertEqual(upload.call_args.kwargs["type"], "authenticated")
            self.assertFalse(upload.call_args.kwargs["overwrite"])
            with self.assertRaises(ValueError):
                storage.url(name)
        self.assertNotEqual(names[0], names[1])

    @override_settings(**CLOUD)
    @patch("config.private_media.cloudinary.uploader.upload")
    def test_public_or_failed_upload_rejected(self, upload):
        upload.side_effect = lambda content, **kw: {
            "public_id": kw["public_id"], "type": "upload", "resource_type": "image", "format": "png",
        }
        with self.assertRaises(PrivateImageUnavailable):
            PrivateImageStorage("profile_photos").save("photo.png", ContentFile(b"x"))
        upload.side_effect = RuntimeError("offline")
        with self.assertRaises(PrivateImageUnavailable):
            PrivateImageStorage("return_evidence").save("photo.png", ContentFile(b"x"))

    @override_settings(CLOUDINARY_PRIVATE_MEDIA_ENABLED=False)
    def test_local_delivery_and_traversal_rejection(self):
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            storage = PrivateImageStorage("profile_photos")
            name = storage.save("profile_photos/test.png", ContentFile(b"private"))
            field = SimpleNamespace(name=name, storage=storage)
            response = private_image_response(field, "profile_photos")
            self.assertEqual(b"".join(response.streaming_content), b"private")
            self.assertIn("no-store", response["Cache-Control"])
            response.close()
            for invalid in ("profile_photos/../return_images/a.png", "https://example.test/a.png",
                            "return_images/a.png", "profile_photos/..\\a.png"):
                with self.assertRaises(Http404):
                    private_image_response(SimpleNamespace(name=invalid, storage=storage), "profile_photos")

    @override_settings(**CLOUD)
    @patch("requests.get")
    def test_cloud_is_proxied_without_returning_url(self, get):
        upstream = get.return_value.__enter__.return_value
        upstream.status_code = 200
        upstream.iter_content.return_value = [b"image bytes"]
        name = "cloudinary-private/zivara/return_evidence/" + "a" * 32 + ".png"
        response = private_image_response(SimpleNamespace(name=name), "return_evidence")
        self.assertEqual(b"".join(response.streaming_content), b"image bytes")
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertNotIn("Location", response)
        self.assertIn("no-store", response["Cache-Control"])
        response.close()
        self.assertFalse(get.call_args.kwargs["allow_redirects"])


@override_settings(CLOUDINARY_PRIVATE_MEDIA_ENABLED=False)
class PrivateAccessTests(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="owner@example.test", full_name="Owner")
        self.other = User.objects.create_user(email="other@example.test", full_name="Other")
        self.admin = User.objects.create_user(email="admin@example.test", full_name="Admin", is_admin=True)
        self.owner.profile_photo = "profile_photos/legacy.png"
        self.owner.save(update_fields=["profile_photo"])
        order = Order.objects.create(user=self.owner, total_amount="100", final_amount="100")
        request = ReturnRequest.objects.create(order=order, reason="Test")
        self.evidence = ReturnImage.objects.create(return_request=request, image="return_images/legacy.png")

    @patch("config.private_views.private_image_response")
    def test_ownership_checked_before_storage_access(self, deliver):
        from django.http import HttpResponse
        deliver.return_value = HttpResponse(b"image", content_type="image/png")
        urls = [f"/api/accounts/profile-photos/{self.owner.pk}/",
                f"/api/orders/private-evidence/{self.evidence.pk}/"]
        for user in (None, self.other):
            self.client.force_authenticate(user)
            for url in urls:
                self.assertIn(self.client.get(url).status_code, (401, 403))
        deliver.assert_not_called()
        for user in (self.owner, self.admin):
            self.client.force_authenticate(user)
            for url in urls:
                self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(deliver.call_count, 4)

    def test_legacy_media_urls_are_denied_and_profile_returns_endpoint(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get("/media/profile_photos/legacy.png").status_code, 404)
        self.assertEqual(self.client.get("/media/return_images/legacy.png").status_code, 404)
        self.assertEqual(self.client.get("/media/products/../profile_photos/legacy.png").status_code, 404)
        response = self.client.get("/api/accounts/profile/")
        self.assertEqual(response.data["profile_photo"], f"/api/accounts/profile-photos/{self.owner.pk}/")
