from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APITestCase

from accounts.models import User
from categories.models import Category
from config.public_media import (
    PREFIX, TAG, PublicImageStorage, PublicImageUploadError, cloud_public_id, image_url, queue_cleanup,
)
from .models import Product, ProductImage, ProductVariant, PublicImageCleanup


CLOUD = dict(CLOUDINARY_PUBLIC_MEDIA_ENABLED=True, CLOUDINARY_CLOUD_NAME="test-cloud",
             CLOUDINARY_API_KEY="test-key", CLOUDINARY_API_SECRET="test-secret")
NAME = PREFIX + "zivara/products/" + "a" * 32


def upload_image(name="photo.png"):
    data = BytesIO()
    Image.new("RGB", (8, 8), "green").save(data, format="PNG")
    return SimpleUploadedFile(name, data.getvalue(), content_type="image/png")


def upload_result(content, **kwargs):
    return {"public_id": kwargs["public_id"], "resource_type": "image",
            "secure_url": "https://example.test/image.png"}


class PublicStorageTests(SimpleTestCase):
    @override_settings(CLOUDINARY_PUBLIC_MEDIA_ENABLED=False)
    def test_local_compatibility_and_no_local_deletion(self):
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            storage = PublicImageStorage("products")
            name = storage.save("products/test.png", ContentFile(b"local"))
            self.assertEqual(storage.url(name), "/media/" + name)
            storage.delete(name)
            self.assertTrue(storage.exists(name))
            with storage.open(name) as file:
                self.assertEqual(file.read(), b"local")

    @override_settings(**CLOUD)
    @patch("config.public_media.cloudinary.uploader.upload", side_effect=upload_result)
    def test_managed_namespaces_and_https(self, upload):
        for namespace in ("products", "categories"):
            storage = PublicImageStorage(namespace)
            name = storage.save("original.png", ContentFile(b"image"))
            self.assertTrue(cloud_public_id(name).startswith("zivara/" + namespace + "/"))
            self.assertTrue(storage.url(name).startswith("https://"))
            self.assertEqual(upload.call_args.kwargs["tags"], [TAG])
            self.assertFalse(upload.call_args.kwargs["overwrite"])
        self.assertEqual(storage.url("https://example.test/image.png"), "https://example.test/image.png")
        self.assertEqual(storage.url("categories/old.png"), "/media/categories/old.png")

    @override_settings(**CLOUD)
    @patch("config.public_media.cloudinary.uploader.upload", side_effect=RuntimeError("provider failure"))
    def test_failed_upload_never_falls_back(self, upload):
        with self.assertRaises(PublicImageUploadError):
            PublicImageStorage("products").save("test.png", ContentFile(b"image"))

    @override_settings(**CLOUD)
    @patch("config.public_media.cloudinary.uploader.upload", return_value={"public_id": "wrong"})
    def test_unverified_upload_is_rejected(self, upload):
        with self.assertRaises(PublicImageUploadError):
            PublicImageStorage("categories").save("test.png", ContentFile(b"image"))


@override_settings(**CLOUD)
class PublicMediaAPITests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="media-admin@example.test", full_name="Admin", is_admin=True)
        self.category = Category.objects.create(name="Rings")
        self.product = Product.objects.create(category=self.category, name="Ring", is_active=False)
        self.variant = ProductVariant.objects.create(product=self.product, colour="Gold", price="100", stock=3)
        self.client.force_authenticate(self.admin)

    @patch("config.public_media.cloudinary.uploader.upload", side_effect=upload_result)
    def test_product_variant_category_uploads_and_public_urls(self, upload):
        response = self.client.post(f"/api/products/{self.product.pk}/images/",
            {"images": [upload_image()], "variant": self.variant.pk}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        image = ProductImage.objects.get(product=self.product)
        self.assertEqual(image.variant_id, self.variant.pk)
        self.assertTrue(image.is_primary)
        self.assertTrue(image_url(image.image).startswith("https://"))
        response = self.client.post("/api/categories/", {"name": "Chains", "image": upload_image()}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["image"].startswith("https://"))
        self.assertEqual(upload.call_count, 2)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get("/api/categories/shop/").status_code, 200)

    @patch("config.public_media.cloudinary.uploader.upload", side_effect=upload_result)
    def test_invalid_and_oversized_rejected_before_upload(self, upload):
        url = f"/api/products/{self.product.pk}/images/"
        invalid = SimpleUploadedFile("bad.png", b"not an image", content_type="image/png")
        self.assertEqual(self.client.post(url, {"images": [invalid]}, format="multipart").status_code, 400)
        large = upload_image()
        large = SimpleUploadedFile("large.png", large.read() + b"x" * (5 * 1024 * 1024), content_type="image/png")
        self.assertEqual(self.client.post(url, {"images": [large]}, format="multipart").status_code, 400)
        upload.assert_not_called()

    @patch("config.public_media.cloudinary.uploader.upload", side_effect=upload_result)
    def test_common_product_image_and_shop_detail(self, upload):
        self.product.is_active = True
        self.product.save(update_fields=["is_active"])
        response = self.client.post(f"/api/products/{self.product.pk}/images/",
            {"images": [upload_image()]}, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        image = ProductImage.objects.get(product=self.product)
        self.assertIsNone(image.variant_id)
        self.client.force_authenticate(None)
        response = self.client.get(f"/api/products/shop/{self.product.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["product"]["primary_image"].startswith("https://"))

    @patch("config.public_media.cloudinary.uploader.destroy", return_value={"result": "ok"})
    @patch("config.public_media.cloudinary.uploader.upload", side_effect=upload_result)
    def test_category_replacement_preserves_reference_on_failure(self, upload, destroy):
        self.category.image = NAME
        self.category.save(update_fields=["image"])
        upload.side_effect = RuntimeError("offline")
        url = f"/api/categories/{self.category.pk}/"
        response = self.client.patch(url, {"image": upload_image()}, format="multipart")
        self.assertEqual(response.status_code, 503)
        self.category.refresh_from_db()
        self.assertEqual(self.category.image.name, NAME)
        destroy.assert_not_called()
        upload.side_effect = upload_result
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(url, {"image": upload_image()}, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        self.category.refresh_from_db()
        self.assertNotEqual(self.category.image.name, NAME)
        destroy.assert_called_once()

    @patch("config.public_media.cloudinary.uploader.destroy", return_value={"result": "ok"})
    @patch("config.public_media.cloudinary.uploader.upload", side_effect=upload_result)
    def test_replacement_failure_and_committed_cleanup(self, upload, destroy):
        image = ProductImage.objects.create(product=self.product, image=NAME, is_primary=True)
        url = f"/api/products/{self.product.pk}/images/{image.pk}/"
        upload.side_effect = RuntimeError("failed")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(url, {"image": upload_image()}, format="multipart")
        self.assertEqual(response.status_code, 503)
        image.refresh_from_db()
        self.assertEqual(image.image.name, NAME)
        destroy.assert_not_called()
        upload.side_effect = upload_result
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(url, {"image": upload_image()}, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        image.refresh_from_db()
        self.assertNotEqual(image.image.name, NAME)
        destroy.assert_called_once()

    @patch("config.public_media.cloudinary.uploader.destroy", return_value={"result": "ok"})
    def test_shared_asset_and_soft_delete_are_preserved(self, destroy):
        ProductImage.objects.create(product=self.product, image=NAME)
        self.category.image = NAME
        self.category.save(update_fields=["image"])
        queue_cleanup(NAME)
        self.assertEqual(PublicImageCleanup.objects.get(name=NAME).status, "referenced")
        self.category.is_deleted = True
        self.category.save(update_fields=["is_deleted"])
        destroy.assert_not_called()

    @patch("config.public_media.cloudinary.uploader.destroy", side_effect=RuntimeError("offline"))
    def test_failed_cleanup_is_durable(self, destroy):
        queue_cleanup(NAME)
        job = PublicImageCleanup.objects.get(name=NAME)
        self.assertEqual(job.status, "pending")
        self.assertEqual(job.last_error, "RuntimeError")

    @patch("config.public_media.cloudinary.uploader.destroy")
    @patch("config.public_media.cloudinary.uploader.upload", side_effect=upload_result)
    def test_rollback_preserves_old_reference_and_tags_orphan(self, upload, destroy):
        image = ProductImage.objects.create(product=self.product, image=NAME)
        with self.assertRaises(RuntimeError), transaction.atomic():
            image.image.save("new.png", upload_image(), save=True)
            raise RuntimeError("rollback")
        image.refresh_from_db()
        self.assertEqual(image.image.name, NAME)
        self.assertEqual(upload.call_args.kwargs["tags"], [TAG])
        destroy.assert_not_called()
