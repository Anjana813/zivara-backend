from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from .private_media import is_private_admin, private_image_response


class PrivateProfilePhotoView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, user_id):
        from accounts.models import User
        user = request.user
        if not user.is_active or user.is_blocked:
            raise PermissionDenied()
        if user.pk != user_id and not is_private_admin(user):
            raise PermissionDenied()
        owner = get_object_or_404(User, pk=user_id)
        return private_image_response(owner.profile_photo, "profile_photos")


class PrivateReturnEvidenceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, image_id):
        from orders.models import ReturnImage
        evidence = get_object_or_404(ReturnImage.objects.select_related("return_request__order"), pk=image_id)
        user = request.user
        if (not user.is_active or user.is_blocked or
                not (evidence.return_request.order.user_id == user.pk or is_private_admin(user))):
            raise PermissionDenied()
        return private_image_response(evidence.image, "return_evidence")
