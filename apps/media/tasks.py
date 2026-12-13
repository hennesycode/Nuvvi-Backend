"""Tareas de mantenimiento del almacenamiento central (Celery)."""
import logging

from celery import shared_task

from .models import MediaAsset
from .services import delete_asset, delete_company_assets

logger = logging.getLogger("django")


@shared_task(name="media.cleanup_asset")
def cleanup_asset(asset_id):
    asset = MediaAsset.objects.filter(pk=asset_id).first()
    if asset is None:
        return {"deleted": False}
    delete_asset(asset)
    return {"deleted": True}


@shared_task(name="media.cleanup_company")
def cleanup_company(company_id):
    from apps.companies.models import Company

    company = Company.objects.filter(pk=company_id).first()
    if company is None:
        return {"deleted": 0}
    return {"deleted": delete_company_assets(company)}
