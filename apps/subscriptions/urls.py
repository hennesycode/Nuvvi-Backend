from rest_framework.routers import DefaultRouter
from . import views

router = DefaultRouter()
router.register(r"subscriptions", views.SubscriptionViewSet, basename="subscription")
router.register(r"subscription-addons", views.SubscriptionAddonViewSet, basename="subscription-addon")
router.register(r"subscription-payments", views.SubscriptionPaymentViewSet, basename="subscription-payment")
urlpatterns = router.urls
