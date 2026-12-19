from django.contrib import admin
from .models import Lead, LeadActivity


class LeadActivityInline(admin.TabularInline):
    model = LeadActivity
    extra = 0
    readonly_fields = ("activity_type", "actor", "description", "metadata", "created_at")


@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ("full_name", "company_name", "email", "source", "funnel_stage", "status", "last_activity_at")
    list_filter = ("status", "funnel_stage", "source", "person_type")
    search_fields = ("first_name", "last_name", "email", "phone", "company_name", "document_number")
    inlines = [LeadActivityInline]
