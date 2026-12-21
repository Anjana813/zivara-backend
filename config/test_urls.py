from django.test import SimpleTestCase
from django.urls import Resolver404, resolve, reverse


class DeploymentUrlTests(SimpleTestCase):
    def test_django_admin_is_separate_from_spa(self):
        self.assertEqual(reverse("admin:index"), "/django-admin/")
        self.assertEqual(resolve("/django-admin/").view_name, "admin:index")
        with self.assertRaises(Resolver404):
            resolve("/admin/dashboard/")

    def test_admin_api_and_upload_routes_remain_available(self):
        self.assertEqual(resolve("/api/adminpanel/returns/").url_name, "admin_return_list")
        self.assertEqual(resolve("/api/products/1/images/").url_name, "product_image_list_create")
        self.assertEqual(resolve("/api/orders/my-orders/1/return-refund/").url_name, "return_refund")
