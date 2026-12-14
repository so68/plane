# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Django imports
from django.db import connection, transaction
from django.db.models import Prefetch, Q
from django.utils import timezone

# Third party imports
from drf_spectacular.utils import OpenApiRequest, OpenApiResponse
from rest_framework import status
from rest_framework.response import Response

# Module imports
from plane.api.serializers import (
    PageCreateSerializer,
    PageSerializer,
    PageUpdateSerializer,
)
from plane.app.permissions import ProjectEntityPermission
from plane.bgtasks.page_transaction_task import page_transaction
from plane.db.models import (
    Page,
    Project,
    ProjectPage,
    UserFavorite,
    UserRecentVisit,
)
from plane.utils.openapi import (
    ARCHIVED_RESPONSE,
    CURSOR_PARAMETER,
    DELETED_RESPONSE,
    EXPAND_PARAMETER,
    EXTERNAL_ID_EXISTS_RESPONSE,
    EXTERNAL_ID_PARAMETER,
    EXTERNAL_SOURCE_PARAMETER,
    FIELDS_PARAMETER,
    INVALID_REQUEST_RESPONSE,
    ORDER_BY_PARAMETER,
    PAGE_CREATE_EXAMPLE,
    PAGE_EXAMPLE,
    PAGE_ID_PARAMETER,
    PAGE_TYPE_PARAMETER,
    PAGE_UPDATE_EXAMPLE,
    PER_PAGE_PARAMETER,
    PROJECT_NOT_FOUND_RESPONSE,
    SEARCH_PARAMETER,
    UNARCHIVED_RESPONSE,
    create_paginated_response,
    page_docs,
)
from plane.utils.order_queryset import PAGE_ORDER_BY_ALLOWLIST, sanitize_order_by

from .base import BaseAPIView
from .issue import is_project_or_workspace_admin, is_restricted_guest

VALID_PAGE_TYPES = frozenset({"all", "public", "private", "archived"})


def _is_restricted_page_guest(user_id, project_id, slug):
    return is_restricted_guest(user_id, project_id, slug) and not is_project_or_workspace_admin(
        user_id, project_id, slug
    )


def _project_pages_queryset(slug, project_id, user):
    queryset = (
        Page.objects.filter(
            workspace__slug=slug,
            project_pages__project_id=project_id,
            project_pages__deleted_at__isnull=True,
        )
        .filter(Q(owned_by=user) | Q(access=Page.PUBLIC_ACCESS))
        .select_related("workspace", "owned_by", "created_by", "updated_by", "parent")
        .prefetch_related(
            Prefetch(
                "project_pages",
                queryset=ProjectPage.objects.filter(deleted_at__isnull=True),
                to_attr="active_project_pages",
            )
        )
        .distinct()
    )
    if _is_restricted_page_guest(user.id, project_id, slug):
        queryset = queryset.filter(owned_by=user)
    return queryset


def _set_archive_state_for_page_and_descendants(page_id, workspace_id, archived_at):
    sql = """
    WITH RECURSIVE descendants AS (
        SELECT id FROM pages
        WHERE id = %s AND workspace_id = %s AND deleted_at IS NULL
        UNION ALL
        SELECT pages.id FROM pages
        INNER JOIN descendants ON pages.parent_id = descendants.id
        WHERE pages.workspace_id = %s AND pages.deleted_at IS NULL
    )
    UPDATE pages SET archived_at = %s WHERE id IN (SELECT id FROM descendants);
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, [str(page_id), str(workspace_id), str(workspace_id), archived_at])


class ProjectPageListCreateAPIEndpoint(BaseAPIView):
    """Project Pages List and Create Endpoint."""

    serializer_class = PageSerializer
    model = Page
    permission_classes = [ProjectEntityPermission]
    use_read_replica = True

    @page_docs(
        operation_id="list_project_pages",
        summary="List project pages",
        description="Retrieve all visible pages in a project with optional filtering, search, and cursor pagination.",
        parameters=[
            PAGE_TYPE_PARAMETER,
            SEARCH_PARAMETER,
            ORDER_BY_PARAMETER,
            EXTERNAL_ID_PARAMETER,
            EXTERNAL_SOURCE_PARAMETER,
            CURSOR_PARAMETER,
            PER_PAGE_PARAMETER,
            FIELDS_PARAMETER,
            EXPAND_PARAMETER,
        ],
        responses={
            200: create_paginated_response(
                PageSerializer,
                "PaginatedPageResponse",
                "Paginated list of project pages",
                "Paginated Project Pages",
            ),
            400: INVALID_REQUEST_RESPONSE,
            404: PROJECT_NOT_FOUND_RESPONSE,
        },
    )
    def get(self, request, slug, project_id):
        """List project pages."""
        Project.objects.get(pk=project_id, workspace__slug=slug)
        queryset = _project_pages_queryset(slug, project_id, request.user)

        page_type = (request.GET.get("type") or "all").lower()
        if page_type not in VALID_PAGE_TYPES:
            return Response(
                {"error": "Invalid type parameter. Expected one of: all, public, private, archived."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if page_type == "public":
            queryset = queryset.filter(access=Page.PUBLIC_ACCESS, archived_at__isnull=True)
        elif page_type == "private":
            queryset = queryset.filter(
                access=Page.PRIVATE_ACCESS,
                owned_by=request.user,
                archived_at__isnull=True,
            )
        elif page_type == "archived":
            queryset = queryset.filter(archived_at__isnull=False)

        search = (request.GET.get("search") or "").strip()
        if search:
            queryset = queryset.filter(name__icontains=search)

        external_id = request.GET.get("external_id")
        if external_id:
            queryset = queryset.filter(external_id=external_id)

        external_source = request.GET.get("external_source")
        if external_source:
            queryset = queryset.filter(external_source=external_source)

        order_by = sanitize_order_by(
            request.GET.get("order_by", "-created_at"),
            PAGE_ORDER_BY_ALLOWLIST,
            default="-created_at",
        )
        queryset = queryset.order_by(order_by, "id")

        return self.paginate(
            request=request,
            queryset=queryset,
            on_results=lambda pages: PageSerializer(
                pages,
                many=True,
                fields=self.fields,
                expand=self.expand,
            ).data,
            default_per_page=20,
            max_per_page=100,
        )

    @page_docs(
        operation_id="create_project_page",
        summary="Create project page",
        description="Create a new page inside a project.",
        request=OpenApiRequest(
            request=PageCreateSerializer,
            examples=[PAGE_CREATE_EXAMPLE],
        ),
        responses={
            201: OpenApiResponse(
                description="Project page created",
                response=PageSerializer,
                examples=[PAGE_EXAMPLE],
            ),
            400: INVALID_REQUEST_RESPONSE,
            404: PROJECT_NOT_FOUND_RESPONSE,
            409: EXTERNAL_ID_EXISTS_RESPONSE,
        },
    )
    def post(self, request, slug, project_id):
        """Create a project page."""
        project = Project.objects.get(pk=project_id, workspace__slug=slug)
        serializer = PageCreateSerializer(
            data=request.data,
            context={
                "workspace_id": project.workspace_id,
                "project_id": project.id,
                "owned_by_id": request.user.id,
            },
        )
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        external_id = serializer.validated_data.get("external_id")
        external_source = serializer.validated_data.get("external_source")
        if external_id and external_source:
            existing_page = Page.objects.filter(
                workspace__slug=slug,
                project_pages__project_id=project_id,
                project_pages__deleted_at__isnull=True,
                external_id=external_id,
                external_source=external_source,
            ).first()
            if existing_page is not None:
                return Response(
                    {
                        "error": "Page with the same external id and external source already exists",
                        "id": str(existing_page.id),
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        page = serializer.save()
        page_transaction.delay(
            new_description_html=page.description_html,
            old_description_html=None,
            page_id=page.id,
        )

        created_page = _project_pages_queryset(slug, project_id, request.user).get(pk=page.id)
        return Response(
            PageSerializer(created_page, fields=self.fields, expand=self.expand).data,
            status=status.HTTP_201_CREATED,
        )


class ProjectPageDetailAPIEndpoint(BaseAPIView):
    """Project Page Retrieve, Update (PUT/PATCH), and Delete Endpoint."""

    serializer_class = PageSerializer
    model = Page
    permission_classes = [ProjectEntityPermission]

    @page_docs(
        operation_id="retrieve_project_page",
        summary="Retrieve project page",
        description="Retrieve a project page by its ID.",
        parameters=[
            PAGE_ID_PARAMETER,
            FIELDS_PARAMETER,
            EXPAND_PARAMETER,
        ],
        responses={
            200: OpenApiResponse(
                description="Project page details",
                response=PageSerializer,
                examples=[PAGE_EXAMPLE],
            ),
        },
    )
    def get(self, request, slug, project_id, page_id):
        """Retrieve a project page."""
        page = _project_pages_queryset(slug, project_id, request.user).get(pk=page_id)
        return Response(
            PageSerializer(page, fields=self.fields, expand=self.expand).data,
            status=status.HTTP_200_OK,
        )

    def _update_page(self, request, slug, project_id, page_id):
        page = _project_pages_queryset(slug, project_id, request.user).get(pk=page_id)

        if page.is_locked:
            return Response(
                {"error": "Page is locked"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if page.archived_at is not None:
            return Response(
                {"error": "Archived page cannot be edited"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = PageUpdateSerializer(page, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        if not serializer.validated_data:
            return Response(
                {"error": "At least one updatable field such as name or description_html must be provided"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if (
            "access" in serializer.validated_data
            and serializer.validated_data["access"] != page.access
            and page.owned_by_id != request.user.id
        ):
            return Response(
                {"error": "Access cannot be updated since this page is owned by someone else"},
                status=status.HTTP_403_FORBIDDEN,
            )

        if "external_id" in serializer.validated_data or "external_source" in serializer.validated_data:
            next_external_id = serializer.validated_data.get("external_id", page.external_id)
            next_external_source = serializer.validated_data.get("external_source", page.external_source)
            if next_external_id and next_external_source:
                existing_page = (
                    Page.objects.filter(
                        workspace__slug=slug,
                        project_pages__project_id=project_id,
                        project_pages__deleted_at__isnull=True,
                        external_id=next_external_id,
                        external_source=next_external_source,
                    )
                    .exclude(pk=page.id)
                    .first()
                )
                if existing_page is not None:
                    return Response(
                        {
                            "error": "Page with the same external id and external source already exists",
                            "id": str(existing_page.id),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

        old_description_html = page.description_html
        updated_page = serializer.save()

        if "description_html" in serializer.validated_data:
            page_transaction.delay(
                new_description_html=updated_page.description_html,
                old_description_html=old_description_html,
                page_id=updated_page.id,
            )

        refreshed = _project_pages_queryset(slug, project_id, request.user).get(pk=updated_page.id)
        return Response(
            PageSerializer(refreshed, fields=self.fields, expand=self.expand).data,
            status=status.HTTP_200_OK,
        )

    @page_docs(
        operation_id="update_project_page",
        summary="Update project page",
        description=(
            "Update a project page's title, HTML content, or metadata. "
            "Locked or archived pages cannot be updated."
        ),
        parameters=[PAGE_ID_PARAMETER],
        request=OpenApiRequest(
            request=PageUpdateSerializer,
            examples=[PAGE_UPDATE_EXAMPLE],
        ),
        responses={
            200: OpenApiResponse(
                description="Project page updated",
                response=PageSerializer,
                examples=[PAGE_EXAMPLE],
            ),
            400: INVALID_REQUEST_RESPONSE,
            409: EXTERNAL_ID_EXISTS_RESPONSE,
        },
    )
    def put(self, request, slug, project_id, page_id):
        """Update a project page (aligned with official Plane SDK/MCP PUT contract)."""
        return self._update_page(request, slug, project_id, page_id)

    @page_docs(
        operation_id="partial_update_project_page",
        summary="Partially update project page",
        description=(
            "Partially update a project page's title, HTML content, or metadata. "
            "Locked or archived pages cannot be updated."
        ),
        parameters=[PAGE_ID_PARAMETER],
        request=OpenApiRequest(
            request=PageUpdateSerializer,
            examples=[PAGE_UPDATE_EXAMPLE],
        ),
        responses={
            200: OpenApiResponse(
                description="Project page updated",
                response=PageSerializer,
                examples=[PAGE_EXAMPLE],
            ),
            400: INVALID_REQUEST_RESPONSE,
            409: EXTERNAL_ID_EXISTS_RESPONSE,
        },
    )
    def patch(self, request, slug, project_id, page_id):
        """Partially update a project page."""
        return self._update_page(request, slug, project_id, page_id)

    @page_docs(
        operation_id="delete_project_page",
        summary="Delete project page",
        description=(
            "Permanently delete an archived project page. Only the page owner or an admin "
            "can delete a page, and it must be archived first."
        ),
        parameters=[PAGE_ID_PARAMETER],
        responses={
            204: DELETED_RESPONSE,
            400: INVALID_REQUEST_RESPONSE,
        },
    )
    def delete(self, request, slug, project_id, page_id):
        """Delete an archived project page."""
        page = _project_pages_queryset(slug, project_id, request.user).get(pk=page_id)

        if page.owned_by_id != request.user.id and not is_project_or_workspace_admin(
            request.user.id, project_id, slug
        ):
            return Response(
                {"error": "Only admin or owner can delete the page"},
                status=status.HTTP_403_FORBIDDEN,
            )

        if page.archived_at is None:
            return Response(
                {"error": "The page should be archived before deleting"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            Page.objects.filter(
                parent_id=page_id,
                workspace__slug=slug,
                project_pages__project_id=project_id,
                project_pages__deleted_at__isnull=True,
            ).update(parent=None)

            page.delete()

            UserFavorite.objects.filter(
                project_id=project_id,
                workspace__slug=slug,
                entity_identifier=page_id,
                entity_type="page",
            ).delete()
            UserRecentVisit.objects.filter(
                project_id=project_id,
                workspace__slug=slug,
                entity_identifier=page_id,
                entity_name="page",
            ).delete(soft=False)

        return Response(status=status.HTTP_204_NO_CONTENT)


class ProjectPageArchiveUnarchiveAPIEndpoint(BaseAPIView):
    """Project Page Archive (POST) and Unarchive (DELETE) Endpoint."""

    serializer_class = PageSerializer
    model = Page
    permission_classes = [ProjectEntityPermission]

    @page_docs(
        operation_id="archive_project_page",
        summary="Archive project page",
        description="Archive a project page and its descendants. Only the page owner or an admin can archive a page.",
        parameters=[PAGE_ID_PARAMETER],
        responses={
            200: ARCHIVED_RESPONSE,
        },
    )
    def post(self, request, slug, project_id, page_id):
        """Archive a project page and its descendants."""
        page = _project_pages_queryset(slug, project_id, request.user).get(pk=page_id)

        if page.owned_by_id != request.user.id and not is_project_or_workspace_admin(
            request.user.id, project_id, slug
        ):
            return Response(
                {"error": "Only the owner or admin can archive the page"},
                status=status.HTTP_403_FORBIDDEN,
            )

        archived_at = timezone.now().date()
        with transaction.atomic():
            UserFavorite.objects.filter(
                entity_type="page",
                entity_identifier=page_id,
                project_id=project_id,
                workspace__slug=slug,
            ).delete()
            _set_archive_state_for_page_and_descendants(page.id, page.workspace_id, archived_at)

        return Response({"archived_at": str(archived_at)}, status=status.HTTP_200_OK)

    @page_docs(
        operation_id="unarchive_project_page",
        summary="Unarchive project page",
        description=(
            "Restore an archived project page and its descendants. "
            "Only the page owner or an admin can unarchive a page."
        ),
        parameters=[PAGE_ID_PARAMETER],
        responses={
            204: UNARCHIVED_RESPONSE,
        },
    )
    def delete(self, request, slug, project_id, page_id):
        """Unarchive a project page and its descendants."""
        page = _project_pages_queryset(slug, project_id, request.user).get(pk=page_id)

        if page.owned_by_id != request.user.id and not is_project_or_workspace_admin(
            request.user.id, project_id, slug
        ):
            return Response(
                {"error": "Only the owner or admin can unarchive the page"},
                status=status.HTTP_403_FORBIDDEN,
            )

        with transaction.atomic():
            if page.parent_id and page.parent and page.parent.archived_at is not None:
                page.parent = None
                page.save(update_fields=["parent"])
            _set_archive_state_for_page_and_descendants(page.id, page.workspace_id, None)

        return Response(status=status.HTTP_204_NO_CONTENT)
