# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Django imports
from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_datetime

# Third party imports
from rest_framework import serializers

# Module imports
from plane.db.models import Page, ProjectPage
from plane.utils.content_validator import validate_html_content

from .base import BaseSerializer


class FlexibleDateField(serializers.DateField):
    """Accepts ISO-8601 date or datetime strings and normalizes to a date."""

    def to_internal_value(self, value):
        if isinstance(value, str) and "T" in value:
            parsed = parse_datetime(value)
            if parsed is not None:
                return parsed.date()
        return super().to_internal_value(value)


class PageSerializer(BaseSerializer):
    """Read serializer for project pages aligned with the v1 REST API & MCP contract."""

    parent_id = serializers.UUIDField(read_only=True)
    projects = serializers.SerializerMethodField()
    project_ids = serializers.SerializerMethodField()

    class Meta:
        model = Page
        fields = [
            "id",
            "name",
            "description_html",
            "description_stripped",
            "description_json",
            "owned_by",
            "access",
            "color",
            "parent_id",
            "is_locked",
            "archived_at",
            "workspace",
            "projects",
            "project_ids",
            "view_props",
            "logo_props",
            "sort_order",
            "external_id",
            "external_source",
            "created_at",
            "updated_at",
            "created_by",
            "updated_by",
        ]
        read_only_fields = fields

    def _get_active_project_ids(self, obj):
        prefetched = getattr(obj, "active_project_pages", None)
        if prefetched is not None:
            return [str(project_page.project_id) for project_page in prefetched]
        return [
            str(project_id)
            for project_id in ProjectPage.objects.filter(
                page_id=obj.id, deleted_at__isnull=True
            ).values_list("project_id", flat=True)
        ]

    def get_projects(self, obj) -> list[str]:
        return self._get_active_project_ids(obj)

    def get_project_ids(self, obj) -> list[str]:
        return self._get_active_project_ids(obj)


class PageCreateSerializer(BaseSerializer):
    """Serializer for creating a project page via the v1 REST API."""

    name = serializers.CharField(required=True, allow_blank=False)
    description_html = serializers.CharField(required=False, allow_blank=True, default="<p></p>")
    access = serializers.ChoiceField(choices=Page.ACCESS_CHOICES, required=False, default=Page.PUBLIC_ACCESS)
    color = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    is_locked = serializers.BooleanField(required=False, default=False)
    archived_at = FlexibleDateField(required=False, allow_null=True, default=None)
    view_props = serializers.JSONField(required=False)
    logo_props = serializers.JSONField(required=False)
    external_id = serializers.CharField(max_length=255, required=False, allow_blank=True, allow_null=True)
    external_source = serializers.CharField(max_length=255, required=False, allow_blank=True, allow_null=True)
    parent_id = serializers.UUIDField(required=False, allow_null=True)

    class Meta:
        model = Page
        fields = [
            "name",
            "description_html",
            "access",
            "color",
            "is_locked",
            "archived_at",
            "view_props",
            "logo_props",
            "external_id",
            "external_source",
            "parent_id",
        ]

    def validate_description_html(self, value):
        is_valid, error_message, sanitized_html = validate_html_content(value)
        if not is_valid:
            raise serializers.ValidationError(error_message)
        return sanitized_html if sanitized_html is not None else value

    def validate_parent_id(self, value):
        if value is None:
            return None

        workspace_id = self.context["workspace_id"]
        project_id = self.context["project_id"]
        owned_by_id = self.context["owned_by_id"]

        parent = (
            Page.objects.filter(
                pk=value,
                workspace_id=workspace_id,
                project_pages__project_id=project_id,
                project_pages__deleted_at__isnull=True,
            )
            .filter(Q(owned_by_id=owned_by_id) | Q(access=Page.PUBLIC_ACCESS))
            .first()
        )
        if parent is None:
            raise serializers.ValidationError("Parent page not found in this project.")
        if parent.archived_at is not None:
            raise serializers.ValidationError("Cannot nest a page under an archived parent page.")
        return parent.id

    def create(self, validated_data):
        workspace_id = self.context["workspace_id"]
        project_id = self.context["project_id"]
        owned_by_id = self.context["owned_by_id"]
        parent_id = validated_data.pop("parent_id", None)

        with transaction.atomic():
            page = Page.objects.create(
                **validated_data,
                parent_id=parent_id,
                workspace_id=workspace_id,
                owned_by_id=owned_by_id,
            )
            ProjectPage.objects.create(
                workspace_id=workspace_id,
                project_id=project_id,
                page_id=page.id,
                created_by_id=page.created_by_id,
                updated_by_id=page.updated_by_id,
            )

        return page


class PageUpdateSerializer(BaseSerializer):
    """Serializer for updating a project page via PUT or PATCH on the v1 REST API."""

    name = serializers.CharField(required=False, allow_blank=False)
    description_html = serializers.CharField(required=False, allow_blank=True)
    access = serializers.ChoiceField(choices=Page.ACCESS_CHOICES, required=False)
    color = serializers.CharField(max_length=255, required=False, allow_blank=True)
    view_props = serializers.JSONField(required=False)
    logo_props = serializers.JSONField(required=False)
    external_id = serializers.CharField(max_length=255, required=False, allow_blank=True, allow_null=True)
    external_source = serializers.CharField(max_length=255, required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Page
        fields = [
            "name",
            "description_html",
            "access",
            "color",
            "view_props",
            "logo_props",
            "external_id",
            "external_source",
        ]

    def validate_description_html(self, value):
        is_valid, error_message, sanitized_html = validate_html_content(value)
        if not is_valid:
            raise serializers.ValidationError(error_message)
        return sanitized_html if sanitized_html is not None else value

    def update(self, instance, validated_data):
        if "description_html" in validated_data and validated_data["description_html"] != instance.description_html:
            # Clear cached Yjs binary and JSON so the live editor re-hydrates from the updated HTML.
            instance.description_binary = None
            instance.description_json = {}

        return super().update(instance, validated_data)
