from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from accounts.models import User
from categories.models import Category
from orders.models import Order, ReturnRequest, ReturnImage
from config.media_migration import (
    Journal, MigrationProblem, checksum_and_validate, identity, local_path,
    migrate_one, rollback_entry, verify_asset,
)
from config.private_media import PrivateImageStorage
from cloudinary.exceptions import NotFound


def make_image(root, name):
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), "green").save(path, "PNG")
    return path


class MigrationFileTests(SimpleTestCase):
    @patch("config.media_migration.cloudinary.uploader.upload")
    def test_private_upload_is_authenticated_and_never_overwrites(self, upload):
        upload.side_effect = lambda source, **kw: {
            "public_id": kw["public_id"], "resource_type": "image", "type": kw["type"],
        }
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            make_image(root, "profile_photos/a.png")
            path, checksum, fmt = checksum_and_validate("profiles", "profile_photos/a.png")
            _, public_id, _ = identity("profiles", 1, "profile_photos/a.png", checksum, fmt)
            PrivateImageStorage("profile_photos").upload_migration(path, public_id, checksum)
        options = upload.call_args.kwargs
        self.assertEqual(options["type"], "authenticated")
        self.assertFalse(options["overwrite"])
        self.assertEqual(options["context"]["zivara_sha256"], checksum)

    def test_private_id_is_scoped_per_record(self):
        a = identity("profiles", 1, "profile_photos/a.png", "a" * 64, "png")
        b = identity("profiles", 2, "profile_photos/a.png", "a" * 64, "png")
        self.assertNotEqual(a, b)
        self.assertTrue(a[2].startswith("cloudinary-private/zivara/profile_photos/"))

    def test_path_validation_and_checksum(self):
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            original = make_image(root, "products/a.png")
            path, digest, fmt = checksum_and_validate("products", "products/a.png")
            self.assertEqual(path, original.resolve())
            self.assertEqual(len(digest), 64)
            self.assertEqual(fmt, "png")
            for name in ("products/../a.png", "https://example.test/a.png", "categories/a.png"):
                with self.assertRaises(MigrationProblem):
                    local_path("products", name)
            with self.assertRaisesMessage(MigrationProblem, "missing_file"):
                checksum_and_validate("products", "products/missing.png")

    @patch("config.media_migration.cloudinary.api.resource")
    def test_verification_checks_delivery_and_checksum(self, resource):
        resource.side_effect = NotFound("missing")
        self.assertFalse(verify_asset("id", "authenticated", "a" * 64))
        resource.side_effect = None
        resource.return_value = {"public_id": "id", "resource_type": "image", "type": "upload",
                                 "context": {"custom": {"zivara_sha256": "a" * 64}}}
        with self.assertRaisesMessage(MigrationProblem, "provider_identity_mismatch"):
            verify_asset("id", "authenticated", "a" * 64)

    def test_journal_is_atomic_and_private_location_is_explicit(self):
        with TemporaryDirectory() as root:
            journal = Journal(Path(root) / "private")
            entry = {"migration_id": "a" * 64, "status": "prepared"}
            journal.write(entry)
            self.assertEqual(journal.get("a" * 64), entry)
            self.assertEqual(list(journal.entries()), [entry])


class MigrationDatabaseTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings_override = override_settings(MEDIA_ROOT=self.temp.name)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.journal = Journal(Path(self.temp.name) / "journal")
        make_image(self.temp.name, "categories/a.png")
        self.category = Category.objects.create(name="Test", image="categories/a.png")

    def test_dry_run_does_not_write_or_upload(self):
        with patch("products.management.commands.migrate_media_to_cloudinary.journal", return_value=self.journal), \
             patch("config.media_migration.upload_asset") as upload:
            call_command("migrate_media_to_cloudinary", scope="categories", dry_run=True, stdout=StringIO())
        upload.assert_not_called()
        self.assertFalse(self.journal.root.exists())
        self.category.refresh_from_db()
        self.assertEqual(self.category.image.name, "categories/a.png")

    @patch("config.media_migration.verify_asset", side_effect=[False, True])
    @patch("config.public_media.PublicImageStorage.upload_migration")
    def test_public_migration_and_rollback(self, upload, verify):
        self.assertEqual(migrate_one("categories", self.category.pk, "categories/a.png", self.journal), "migrated")
        self.category.refresh_from_db()
        self.assertTrue(self.category.image.name.startswith("cloudinary-public/"))
        entry = next(self.journal.entries())
        self.assertEqual(rollback_entry(entry, self.journal), "restorable")
        self.assertEqual(rollback_entry(entry, self.journal, apply=True), "rolled_back")
        self.category.refresh_from_db()
        self.assertEqual(self.category.image.name, "categories/a.png")
        self.assertTrue((Path(self.temp.name) / "categories/a.png").is_file())
        upload.assert_called_once()

    @patch("config.media_migration.verify_asset", side_effect=[False, True])
    @patch("config.private_media.PrivateImageStorage.upload_migration")
    def test_private_migration_uses_authenticated_reference(self, upload, verify):
        make_image(self.temp.name, "profile_photos/a.png")
        user = User.objects.create_user(email="customer@example.test", full_name="Customer",
                                        profile_photo="profile_photos/a.png")
        self.assertEqual(migrate_one("profiles", user.pk, "profile_photos/a.png", self.journal), "migrated")
        user.refresh_from_db()
        self.assertTrue(user.profile_photo.name.startswith("cloudinary-private/zivara/profile_photos/"))
        self.assertEqual(self.journal.get(next(self.journal.entries())["migration_id"])["delivery_type"], "authenticated")

    @patch("config.media_migration.verify_asset", side_effect=[False, True])
    @patch("config.private_media.PrivateImageStorage.upload_migration")
    def test_return_evidence_remains_authenticated(self, upload, verify):
        make_image(self.temp.name, "return_images/a.png")
        user = User.objects.create_user(email="return@example.test", full_name="Customer")
        order = Order.objects.create(user=user, total_amount="100", final_amount="100")
        request = ReturnRequest.objects.create(order=order, reason="Test")
        image = ReturnImage.objects.create(return_request=request, image="return_images/a.png")
        self.assertEqual(migrate_one("return-evidence", image.pk, "return_images/a.png", self.journal), "migrated")
        image.refresh_from_db()
        self.assertTrue(image.image.name.startswith("cloudinary-private/zivara/return_evidence/"))
        self.assertTrue((Path(self.temp.name) / "return_images/a.png").exists())

    @patch("config.media_migration.verify_asset", return_value=True)
    def test_database_failure_keeps_recovery_information(self, verify):
        from django.db.models.query import QuerySet
        with patch.object(QuerySet, "update", side_effect=RuntimeError("database failure")):
            result = migrate_one("categories", self.category.pk, "categories/a.png", self.journal)
        self.assertEqual(result, "failed")
        self.category.refresh_from_db()
        self.assertEqual(self.category.image.name, "categories/a.png")
        self.assertEqual(next(self.journal.entries())["status"], "failed")

    @patch("config.media_migration.verify_asset", return_value=False)
    @patch("config.public_media.PublicImageStorage.upload_migration", side_effect=MigrationProblem("upload_failed_or_uncertain"))
    def test_upload_failure_retains_original_and_resume_record(self, upload, verify):
        self.assertEqual(migrate_one("categories", self.category.pk, "categories/a.png", self.journal), "failed")
        self.category.refresh_from_db()
        self.assertEqual(self.category.image.name, "categories/a.png")
        self.assertEqual(next(self.journal.entries())["status"], "failed")
        self.assertEqual(migrate_one("categories", self.category.pk, "categories/a.png", self.journal), "skipped")

    @patch("config.media_migration.verify_asset", return_value=True)
    @patch("config.public_media.PublicImageStorage.upload_migration")
    def test_interrupted_upload_resumes_without_reupload(self, upload, verify):
        self.assertEqual(migrate_one("categories", self.category.pk, "categories/a.png", self.journal, resume=True), "migrated")
        upload.assert_not_called()

    @patch("config.public_media.PublicImageStorage.upload_migration")
    def test_changed_reference_is_never_overwritten(self, upload):
        def concurrent_replacement(*args):
            Category.objects.filter(pk=self.category.pk).update(image="categories/new.png")
            return True
        with patch("config.media_migration.verify_asset", side_effect=concurrent_replacement):
            self.assertEqual(migrate_one("categories", self.category.pk, "categories/a.png", self.journal), "failed")
        self.category.refresh_from_db()
        self.assertEqual(self.category.image.name, "categories/new.png")
