from django.urls import path

from .views import MediaDetailView, MediaFileView, MediaUploadView, MediaUrlView

urlpatterns = [
    path("images/", MediaUploadView.as_view(), name="media-image-upload"),
    path("assets/<uuid:asset_id>/", MediaDetailView.as_view(), name="media-asset-detail"),
    path("assets/<uuid:asset_id>/file/", MediaFileView.as_view(), name="media-asset-file"),
    path("assets/<uuid:asset_id>/url/", MediaUrlView.as_view(), name="media-asset-url"),
]
