from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    AccountViewSet,
    AuditLogViewSet,
    ClientBonusTransactionViewSet,
    ClientViewSet,
    DocumentTemplateViewSet,
    FinanceCategoryViewSet,
    PaymentViewSet,
    MeasurementSheetViewSet,
    MeasurementScanSessionViewSet,
    ProjectCommentViewSet,
    ProjectCustomFieldViewSet,
    ProjectStatusViewSet,
    ProductionPlanViewSet,
    ProjectViewSet,
    TaskViewSet,
    TaskTemplateViewSet,
    UserViewSet,
    address_suggestions_view,
    chat_settings_view,
    bonus_promo_preview_view,
    cash_forecast_view,
    calculator_quote_detail_view,
    calculator_quotes_view,
    calculator_settings_view,
    finance_analytics_view,
    global_search_view,
    health_view,
    menu_settings_view,
    me_view,
    yandex_disk_folders_view,
    yandex_disk_oauth_callback_view,
    yandex_disk_oauth_complete_view,
    yandex_disk_oauth_start_view,
    yandex_disk_settings_view,
)
from .public_calculator import (
    calculator_lead_detail_view,
    calculator_leads_view,
    public_calculator_calculate_view,
    public_calculator_config_view,
    public_calculator_lead_view,
)
from .public_production import public_production_intake_view
from .public_designer_chat import public_designer_chat_view
from .mcp_gateway import mcp_view
from .archive_quote_engine import quote_pdf_view
from .mcp_oauth import authorize as mcp_oauth_authorize, register_client as mcp_oauth_register, token as mcp_oauth_token

router = DefaultRouter()
router.register(r"clients", ClientViewSet, basename="clients")
router.register(r"client-bonus-transactions", ClientBonusTransactionViewSet, basename="client-bonus-transactions")
router.register(r"projects", ProjectViewSet, basename="projects")
router.register(r"payments", PaymentViewSet, basename="payments")
router.register(r"project-comments", ProjectCommentViewSet, basename="project-comments")
router.register(r"production-plans", ProductionPlanViewSet, basename="production-plans")
router.register(r"measurement-sheets", MeasurementSheetViewSet, basename="measurement-sheets")
router.register(r"measurement-scan-sessions", MeasurementScanSessionViewSet, basename="measurement-scan-sessions")
router.register(r"project-statuses", ProjectStatusViewSet, basename="project-statuses")
router.register(r"finance-categories", FinanceCategoryViewSet, basename="finance-categories")
router.register(r"accounts", AccountViewSet, basename="accounts")
router.register(r"project-custom-fields", ProjectCustomFieldViewSet, basename="project-custom-fields")
router.register(r"document-templates", DocumentTemplateViewSet, basename="document-templates")
router.register(r"tasks", TaskViewSet, basename="tasks")
router.register(r"task-templates", TaskTemplateViewSet, basename="task-templates")
router.register(r"audit-logs", AuditLogViewSet, basename="audit-logs")
router.register(r"users", UserViewSet, basename="users")

urlpatterns = [
    path("mcp/", mcp_view),
    path("mcp/oauth/register/", mcp_oauth_register),
    path("mcp/oauth/authorize/", mcp_oauth_authorize),
    path("mcp/oauth/token/", mcp_oauth_token),
    path("health/", health_view),
    path("me/", me_view),
    path("menu-settings/", menu_settings_view),
    path("bonus-promo-preview/", bonus_promo_preview_view),
    path("finance-analytics/", finance_analytics_view),
    path("cash-forecast/", cash_forecast_view),
    path("global-search/", global_search_view),
    path("address-suggestions/", address_suggestions_view),
    path("chat-settings/", chat_settings_view),
    path("calculator-quotes/", calculator_quotes_view),
    path("calculator-quote-pdf/<str:token>/", quote_pdf_view),
    path("calculator-quotes/<str:quote_id>/", calculator_quote_detail_view),
    path("calculator-settings/", calculator_settings_view),
    path("public-calculator/config/", public_calculator_config_view),
    path("public-calculator/calculate/", public_calculator_calculate_view),
    path("public-calculator/lead/", public_calculator_lead_view),
    path("public-production/intake/", public_production_intake_view),
    path("public-production/chat/", public_designer_chat_view),
    path("calculator-leads/", calculator_leads_view),
    path("calculator-leads/<int:lead_id>/", calculator_lead_detail_view),
    path("yandex-disk-folders/", yandex_disk_folders_view),
    path("yandex-disk/oauth/start/", yandex_disk_oauth_start_view),
    path("yandex-disk/oauth/complete/", yandex_disk_oauth_complete_view),
    path("yandex-disk/oauth/callback/", yandex_disk_oauth_callback_view),
    path("yandex-disk-settings/", yandex_disk_settings_view),
    path("projects", ProjectViewSet.as_view({"get": "list", "post": "create"}), name="projects-no-slash"),
    path("", include(router.urls)),
]
