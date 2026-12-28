from django.urls import path

from .public_registration import (
    PublicClientCatalogsView,
    PublicClientIdentityCheckView,
    PublicClientRegisterView,
)
from .views import CompanyArchiveView, CompanyCatalogsView, CompanyDetailView, CompanyDisableProviderView, CompanyEnableProviderView, CompanyIdentityCheckView, CompanyImpersonateView, CompanyListCreateView, CompanyProviderSyncStatusView, CompanyReconcileView, CompanySettingsView, CompanyStatsView, CompanySyncView, CompanyDianConfigurationView
from .views_dian import (
    AdminDianAuthorizeView,
    AdminDianCompanyReadinessView,
    AdminDianOverviewView,
    PortalDianCertificateView,
    PortalDianOnboardingView,
    PortalDianResolutionsSyncView,
    PortalDianRunTestView,
    PortalDianSoftwareView,
    PortalDianSyncView,
    PortalDianTestStatusView,
)

urlpatterns = [
    path("public/client-registration/catalogs/", PublicClientCatalogsView.as_view(), name="public-client-registration-catalogs"),
    path("public/client-registration/identity-check/", PublicClientIdentityCheckView.as_view(), name="public-client-registration-identity-check"),
    path("public/client-registration/", PublicClientRegisterView.as_view(), name="public-client-registration"),
    path("admin/companies/", CompanyListCreateView.as_view(), name="admin-companies"),
    path("admin/companies/catalogs/", CompanyCatalogsView.as_view(), name="admin-company-catalogs"),
    path("admin/companies/provider-sync-status/", CompanyProviderSyncStatusView.as_view(), name="admin-company-provider-sync-status"),
    path("admin/companies/identity-check/", CompanyIdentityCheckView.as_view(), name="admin-company-identity-check"),
    path("admin/companies/reconcile/", CompanyReconcileView.as_view(), name="admin-company-reconcile"),
    path("admin/companies/dian-overview/", AdminDianOverviewView.as_view(), name="admin-companies-dian-overview"),
    path("admin/companies/<uuid:pk>/", CompanyDetailView.as_view(), name="admin-company-detail"),
    path("admin/companies/<uuid:pk>/sync/", CompanySyncView.as_view(), name="admin-company-sync"),
    path("admin/companies/<uuid:pk>/enable-provider/", CompanyEnableProviderView.as_view(), name="admin-company-enable-provider"),
    path("admin/companies/<uuid:pk>/disable-provider/", CompanyDisableProviderView.as_view(), name="admin-company-disable-provider"),
    path("admin/companies/<uuid:pk>/archive/", CompanyArchiveView.as_view(), name="admin-company-archive"),
    path("admin/companies/<uuid:pk>/impersonate/", CompanyImpersonateView.as_view(), name="admin-company-impersonate"),
    path("admin/companies/<uuid:pk>/stats/", CompanyStatsView.as_view(), name="admin-company-stats"),
    path("admin/companies/<uuid:pk>/settings/", CompanySettingsView.as_view(), name="admin-company-settings"),
    path("admin/companies/<uuid:pk>/dian/", CompanyDianConfigurationView.as_view(), name="admin-company-dian-configuration"),
    path("admin/companies/<uuid:pk>/dian-readiness/", AdminDianCompanyReadinessView.as_view(), name="admin-company-dian-readiness"),
    path("admin/companies/<uuid:pk>/dian-authorize/", AdminDianAuthorizeView.as_view(), name="admin-company-dian-authorize"),
    path("portal/dian-onboarding/", PortalDianOnboardingView.as_view(), name="portal-dian-onboarding"),
    path("portal/dian-onboarding/sync/", PortalDianSyncView.as_view(), name="portal-dian-sync"),
    path("portal/dian-onboarding/software/", PortalDianSoftwareView.as_view(), name="portal-dian-software"),
    path("portal/dian-onboarding/certificate/", PortalDianCertificateView.as_view(), name="portal-dian-certificate"),
    path("portal/dian-onboarding/run-test/", PortalDianRunTestView.as_view(), name="portal-dian-run-test"),
    path("portal/dian-onboarding/test-status/", PortalDianTestStatusView.as_view(), name="portal-dian-test-status"),
    path("portal/dian-onboarding/sync-resolutions/", PortalDianResolutionsSyncView.as_view(), name="portal-dian-resolutions-sync"),
]
