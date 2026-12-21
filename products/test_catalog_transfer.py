"""Opt-in verification of a real export in Django's isolated PostgreSQL test database."""
import os
from unittest import skipUnless

from django.test import TransactionTestCase

from products.catalog_transfer import import_catalog, read_export, verify_catalog


@skipUnless(os.environ.get("CATALOG_TEST_EXPORT"), "Set CATALOG_TEST_EXPORT to verify a catalog export.")
class CatalogExportImportTest(TransactionTestCase):
    def test_export_import_into_isolated_database(self):
        data = read_export(os.environ["CATALOG_TEST_EXPORT"])
        import_catalog(data)
        verify_catalog(data)
