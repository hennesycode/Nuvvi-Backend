"""API central de media: carga, metadatos, entrega autenticada y URLs firmadas."""
import logging

from django.conf import settings
from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.audit.models import AuditLog
from apps.audit.services import write_audit_log

from .models import MediaAsset
from .permissions import get_authorized_asset, resolve_media_company
from .serializers import MediaAssetSerializer
from .services import MediaStorageUnavailable, delete_asset, open_variant, signed_url, upload_image

logger = logging.getLogger("django")

PROFILE_BY_MODULE = {
    MediaAsset.Module.LOGOS: "logo",
    MediaAsset.Module.AVATARS: "avatar",
}


def _audit(request, tenant, action, asset, message):
    try:
        write_audit_log(
            request=request,
            tenant=tenant,
            action=action,
            entity="media.asset",
            entity_id=str(asset.pk),
            status=AuditLog.STATUS_SUCCESS,
            message=message,
            metadata={
                "company_id": str(asset.company_id),
                "module": asset.module,
                "visibility": asset.visibility,
                "optimized_size": asset.optimized_size,
            },
        )
    except Exception:  # la auditoría no debe tumbar la entrega de una imagen válida
        logger.warning("No se pudo auditar la operación de media %s", action, exc_info=True)


class MediaUploadView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, tenant, _role = resolve_media_company(request, write=True)
        upload = request.FILES.get("image")
        module = str(request.data.get("module") or MediaAsset.Module.OTHER).strip()
        if module not in dict(MediaAsset.Module.choices):
            return Response({"module": ["Módulo de media no válido."]}, status=status.HTTP_400_BAD_REQUEST)
        visibility = str(request.data.get("visibility") or MediaAsset.Visibility.PRIVATE)
        if visibility not in dict(MediaAsset.Visibility.choices):
            return Response({"visibility": ["Visibilidad no válida."]}, status=status.HTTP_400_BAD_REQUEST)
        if visibility == MediaAsset.Visibility.PUBLIC and not getattr(settings, "MEDIA_ALLOW_PUBLIC_ASSETS", False):
            return Response(
                {"visibility": ["La entrega pública está deshabilitada; usa imágenes privadas."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if visibility == MediaAsset.Visibility.PUBLIC and module != MediaAsset.Module.LOGOS:
            return Response(
                {"visibility": ["Solo los logos pueden publicarse en el prefijo público."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        asset = upload_image(
            company=company,
            upload=upload,
            module=module,
            object_id=request.data.get("object_id") or None,
            created_by=request.user,
            visibility=visibility,
            profile=PROFILE_BY_MODULE.get(module, "product"),
        )
        _audit(request, tenant, "media_cargada", asset, "Imagen cargada en el almacenamiento central.")
        return Response(MediaAssetSerializer(asset).data, status=status.HTTP_201_CREATED)


class MediaDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, asset_id):
        _company, _tenant, _role, asset = get_authorized_asset(request, asset_id)
        return Response(MediaAssetSerializer(asset).data)

    def delete(self, request, asset_id):
        _company, tenant, _role, asset = get_authorized_asset(request, asset_id, write=True)
        company_id = str(asset.company_id)
        module = asset.module
        delete_asset(asset)
        try:
            write_audit_log(
                request=request,
                tenant=tenant,
                action="media_eliminada",
                entity="media.asset",
                entity_id=str(asset_id),
                status=AuditLog.STATUS_SUCCESS,
                message="Imagen eliminada del almacenamiento central.",
                metadata={"company_id": company_id, "module": module},
            )
        except Exception:
            logger.warning("No se pudo auditar la eliminación de media %s", asset_id, exc_info=True)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MediaFileView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, asset_id):
        _company, _tenant, _role, asset = get_authorized_asset(request, asset_id)
        variant = str(request.query_params.get("variant") or "full")
        data, content_type = open_variant(asset, variant)
        response = HttpResponse(data, content_type=content_type)
        public = asset.visibility == MediaAsset.Visibility.PUBLIC
        response["Cache-Control"] = (
            "public, max-age=31536000, immutable" if public else "private, no-store"
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Disposition"] = "inline"
        return response


class MediaUrlView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, asset_id):
        _company, _tenant, _role, asset = get_authorized_asset(request, asset_id)
        variant = str(request.query_params.get("variant") or "medium")
        signed = signed_url(asset, variant)
        return Response({"enabled": signed is not None, **(signed or {})})
