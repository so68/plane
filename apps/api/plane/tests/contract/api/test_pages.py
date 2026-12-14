# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Contract tests for the v1 Project Pages REST API aligned with Plane MCP paths."""

from unittest import mock
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from plane.db.models import (
    APIToken,
    Page,
    Project,
    ProjectMember,
    ProjectPage,
    User,
    UserFavorite,
    UserRecentVisit,
    WorkspaceMember,
)

ADMIN, MEMBER, GUEST = 20, 15, 5


def _make_user(workspace, project, ws_role, project_role):
    uid = uuid4().hex[:8]
    user = User.objects.create(email=f"page-u-{uid}@plane.so", username=f"page_u_{uid}")
    user.set_password("test-password")
    user.save()
    WorkspaceMember.objects.create(workspace=workspace, member=user, role=ws_role, is_active=True)
    if project_role is not None:
        ProjectMember.objects.create(
            project=project,
            member=user,
            workspace=workspace,
            role=project_role,
            is_active=True,
        )
    return user


def _client_for(user):
    token = APIToken.objects.create(user=user, label=f"token-{uuid4().hex[:8]}")
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=token.token)
    return client


def _make_page(
    workspace,
    project,
    owner,
    *,
    name="Test Page",
    description_html="<p>Hello world</p>",
    access=Page.PUBLIC_ACCESS,
    is_locked=False,
    archived_at=None,
    parent=None,
    external_id=None,
    external_source=None,
    description_binary=None,
):
    page = Page(
        workspace=workspace,
        owned_by=owner,
        name=name,
        description_html=description_html,
        access=access,
        is_locked=is_locked,
        archived_at=archived_at,
        parent=parent,
        external_id=external_id,
        external_source=external_source,
        description_binary=description_binary,
    )
    page.save(created_by_id=owner.id)
    ProjectPage.objects.create(workspace=workspace, project=project, page=page)
    return page


def _pages_url(workspace, project):
    return f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/pages/"


def _page_detail_url(workspace, project, page_id):
    return f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/pages/{page_id}/"


def _page_archive_url(workspace, project, page_id):
    return f"/api/v1/workspaces/{workspace.slug}/projects/{project.id}/pages/{page_id}/archive/"


@pytest.fixture
def project(db, workspace, create_user):
    project = Project.objects.create(
        name="Pages Project",
        identifier="PGV1",
        workspace=workspace,
        created_by=create_user,
        page_view=True,
    )
    ProjectMember.objects.create(
        project=project,
        member=create_user,
        workspace=workspace,
        role=ADMIN,
        is_active=True,
    )
    return project


@pytest.fixture
def other_project(db, workspace, create_user):
    project = Project.objects.create(
        name="Other Project",
        identifier="PGOT",
        workspace=workspace,
        created_by=create_user,
        page_view=True,
    )
    ProjectMember.objects.create(
        project=project,
        member=create_user,
        workspace=workspace,
        role=ADMIN,
        is_active=True,
    )
    return project


@pytest.fixture
def member_user(db, workspace, project):
    return _make_user(workspace, project, MEMBER, MEMBER)


@pytest.fixture
def other_member_user(db, workspace, project):
    return _make_user(workspace, project, MEMBER, MEMBER)


@pytest.fixture
def guest_user(db, workspace, project):
    return _make_user(workspace, project, GUEST, GUEST)


@pytest.mark.contract
@pytest.mark.django_db
class TestProjectPageListCreateAPIEndpoint:
    def test_create_project_page_success(self, api_key_client, workspace, project, create_user):
        url = _pages_url(workspace, project)
        payload = {
            "name": "Architecture Doc",
            "description_html": "<p>System overview</p>",
            "access": Page.PUBLIC_ACCESS,
            "color": "#4ECDC4",
            "external_id": "doc-1",
            "external_source": "notion",
        }
        with mock.patch("plane.api.views.page.page_transaction") as mock_tx:
            response = api_key_client.post(url, payload, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.data
        data = response.data
        assert data["name"] == "Architecture Doc"
        assert data["description_html"] == "<p>System overview</p>"
        assert data["description_stripped"] == "System overview"
        assert str(data["owned_by"]) == str(create_user.id)
        assert str(data["workspace"]) == str(workspace.id)
        assert data["projects"] == [str(project.id)]
        assert data["project_ids"] == [str(project.id)]
        assert data["parent_id"] is None
        assert data["access"] == Page.PUBLIC_ACCESS
        assert data["color"] == "#4ECDC4"
        assert data["is_locked"] is False
        assert data["archived_at"] is None
        assert data["external_id"] == "doc-1"
        assert data["external_source"] == "notion"
        assert ProjectPage.objects.filter(project=project, page_id=data["id"], deleted_at__isnull=True).exists()
        mock_tx.delay.assert_called_once()

    def test_create_project_page_sanitizes_html(self, api_key_client, workspace, project):
        url = _pages_url(workspace, project)
        with mock.patch("plane.api.views.page.page_transaction"):
            response = api_key_client.post(
                url,
                {"name": "XSS Check", "description_html": "<p>Safe</p><script>alert(1)</script>"},
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.data
        assert "<script>" not in response.data["description_html"]
        assert "Safe" in response.data["description_html"]

    def test_create_project_page_requires_name(self, api_key_client, workspace, project):
        url = _pages_url(workspace, project)
        response = api_key_client.post(url, {"description_html": "<p>No title</p>"}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_nested_page_and_report_parent_id(self, api_key_client, workspace, project, create_user):
        parent = _make_page(workspace, project, create_user, name="Parent")
        with mock.patch("plane.api.views.page.page_transaction"):
            create_resp = api_key_client.post(
                _pages_url(workspace, project),
                {"name": "Child", "description_html": "<p>Nested</p>", "parent_id": str(parent.id)},
                format="json",
            )

        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.data
        child_id = create_resp.data["id"]
        assert str(create_resp.data["parent_id"]) == str(parent.id)

        list_resp = api_key_client.get(_pages_url(workspace, project))
        assert list_resp.status_code == status.HTTP_200_OK
        by_id = {str(row["id"]): row for row in list_resp.data["results"]}
        assert str(child_id) in by_id
        assert str(by_id[str(child_id)]["parent_id"]) == str(parent.id)

        retrieve_resp = api_key_client.get(_page_detail_url(workspace, project, child_id))
        assert retrieve_resp.status_code == status.HTTP_200_OK
        assert str(retrieve_resp.data["parent_id"]) == str(parent.id)

    def test_create_nested_page_rejects_foreign_project_or_archived_parent(
        self, api_key_client, workspace, project, other_project, create_user
    ):
        foreign_parent = _make_page(workspace, other_project, create_user, name="Other Project Page")
        archived_parent = _make_page(
            workspace, project, create_user, name="Archived Parent", archived_at=timezone.now().date()
        )

        resp_foreign = api_key_client.post(
            _pages_url(workspace, project),
            {"name": "Child", "description_html": "<p>x</p>", "parent_id": str(foreign_parent.id)},
            format="json",
        )
        assert resp_foreign.status_code == status.HTTP_400_BAD_REQUEST

        resp_archived = api_key_client.post(
            _pages_url(workspace, project),
            {"name": "Child", "description_html": "<p>x</p>", "parent_id": str(archived_parent.id)},
            format="json",
        )
        assert resp_archived.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_duplicate_external_id_returns_409(self, api_key_client, workspace, project, create_user):
        existing = _make_page(
            workspace, project, create_user, external_id="ext-1", external_source="confluence"
        )
        response = api_key_client.post(
            _pages_url(workspace, project),
            {
                "name": "Duplicate",
                "description_html": "<p>dup</p>",
                "external_id": "ext-1",
                "external_source": "confluence",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_409_CONFLICT
        assert str(response.data["id"]) == str(existing.id)

    def test_list_project_pages_filters_search_pagination_and_expand(
        self, api_key_client, workspace, project, create_user, member_user
    ):
        p_pub = _make_page(workspace, project, create_user, name="Alpha Roadmap", access=Page.PUBLIC_ACCESS)
        p_priv = _make_page(workspace, project, create_user, name="Beta Secret", access=Page.PRIVATE_ACCESS)
        p_arch = _make_page(
            workspace, project, create_user, name="Gamma Old", archived_at=timezone.now().date()
        )
        # Another user's private page must never appear in admin's list.
        _make_page(workspace, project, member_user, name="Member Private", access=Page.PRIVATE_ACCESS)

        url = _pages_url(workspace, project)

        all_resp = api_key_client.get(url)
        assert all_resp.status_code == status.HTTP_200_OK
        assert all_resp.data["total_count"] == 3
        assert {str(r["id"]) for r in all_resp.data["results"]} == {str(p_pub.id), str(p_priv.id), str(p_arch.id)}

        pub_resp = api_key_client.get(url, {"type": "public"})
        assert {str(r["id"]) for r in pub_resp.data["results"]} == {str(p_pub.id)}

        priv_resp = api_key_client.get(url, {"type": "private"})
        assert {str(r["id"]) for r in priv_resp.data["results"]} == {str(p_priv.id)}

        arch_resp = api_key_client.get(url, {"type": "archived"})
        assert {str(r["id"]) for r in arch_resp.data["results"]} == {str(p_arch.id)}

        bad_type_resp = api_key_client.get(url, {"type": "unknown"})
        assert bad_type_resp.status_code == status.HTTP_400_BAD_REQUEST

        search_resp = api_key_client.get(url, {"search": "roadmap"})
        assert {str(r["id"]) for r in search_resp.data["results"]} == {str(p_pub.id)}

        # Pagination
        page1 = api_key_client.get(url, {"per_page": 2, "order_by": "name"})
        assert page1.status_code == status.HTTP_200_OK
        assert len(page1.data["results"]) == 2
        assert page1.data["next_page_results"] is True
        page2 = api_key_client.get(url, {"per_page": 2, "cursor": page1.data["next_cursor"], "order_by": "name"})
        assert page2.status_code == status.HTTP_200_OK
        assert len(page2.data["results"]) == 1
        assert page2.data["next_page_results"] is False

        # Invalid order_by safely falls back instead of 500
        safe_order = api_key_client.get(url, {"order_by": "owned_by__password"})
        assert safe_order.status_code == status.HTTP_200_OK

        # Fields and expand
        expanded = api_key_client.get(url, {"fields": "id,name,owned_by", "expand": "owned_by"})
        assert expanded.status_code == status.HTTP_200_OK
        first = expanded.data["results"][0]
        assert set(first.keys()) == {"id", "name", "owned_by"}
        assert isinstance(first["owned_by"], dict)
        assert str(first["owned_by"]["id"]) == str(create_user.id)


@pytest.mark.contract
@pytest.mark.django_db
class TestProjectPageDetailAndLifecycleAPIEndpoint:
    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_update_project_page_via_put_and_patch(
        self, api_key_client, workspace, project, create_user, method
    ):
        page = _make_page(
            workspace,
            project,
            create_user,
            name="Draft",
            description_html="<p>v1</p>",
            description_binary=b"stale-yjs-state",
        )
        url = _page_detail_url(workspace, project, page.id)

        with mock.patch("plane.api.views.page.page_transaction") as mock_tx:
            response = getattr(api_key_client, method)(
                url,
                {"name": "Final", "description_html": "<p>v2</p><script>bad()</script>"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["name"] == "Final"
        assert "v2" in response.data["description_html"]
        assert "<script>" not in response.data["description_html"]
        page.refresh_from_db()
        assert page.name == "Final"
        assert page.description_binary is None
        assert page.description_json == {}
        mock_tx.delay.assert_called_once()

    def test_update_name_only_preserves_description_binary(self, api_key_client, workspace, project, create_user):
        page = _make_page(
            workspace,
            project,
            create_user,
            name="Old Name",
            description_html="<p>body</p>",
            description_binary=b"yjs-state",
        )
        response = api_key_client.put(
            _page_detail_url(workspace, project, page.id),
            {"name": "New Name"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        page.refresh_from_db()
        assert page.name == "New Name"
        assert bytes(page.description_binary) == b"yjs-state"

    def test_update_empty_payload_refused(self, api_key_client, workspace, project, create_user):
        page = _make_page(workspace, project, create_user)
        response = api_key_client.put(_page_detail_url(workspace, project, page.id), {}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "name or description_html" in response.data["error"]

    def test_update_ignores_system_and_parent_fields(
        self, api_key_client, workspace, project, create_user, member_user
    ):
        other = _make_page(workspace, project, create_user, name="Other")
        page = _make_page(workspace, project, create_user, name="Target")

        response = api_key_client.patch(
            _page_detail_url(workspace, project, page.id),
            {
                "name": "Updated",
                "is_locked": True,
                "archived_at": "2020-01-01",
                "parent_id": str(other.id),
                "owned_by": str(member_user.id),
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        page.refresh_from_db()
        assert page.name == "Updated"
        assert page.is_locked is False
        assert page.archived_at is None
        assert page.parent_id is None
        assert page.owned_by_id == create_user.id

    def test_update_refuses_locked_and_archived_pages(self, api_key_client, workspace, project, create_user):
        locked = _make_page(workspace, project, create_user, is_locked=True)
        archived = _make_page(workspace, project, create_user, archived_at=timezone.now().date())

        resp_locked = api_key_client.put(
            _page_detail_url(workspace, project, locked.id), {"name": "Edit"}, format="json"
        )
        assert resp_locked.status_code == status.HTTP_400_BAD_REQUEST

        resp_archived = api_key_client.patch(
            _page_detail_url(workspace, project, archived.id), {"name": "Edit"}, format="json"
        )
        assert resp_archived.status_code == status.HTTP_400_BAD_REQUEST

    def test_archive_unarchive_and_delete_lifecycle(self, api_key_client, workspace, project, create_user):
        parent = _make_page(workspace, project, create_user, name="Parent")
        child = _make_page(workspace, project, create_user, name="Child", parent=parent)
        UserFavorite.objects.create(
            workspace=workspace,
            project=project,
            user=create_user,
            entity_type="page",
            entity_identifier=parent.id,
        )
        UserRecentVisit.objects.create(
            workspace=workspace,
            project=project,
            user=create_user,
            entity_name="page",
            entity_identifier=parent.id,
        )

        # Unarchived page cannot be deleted
        del_unarchived = api_key_client.delete(_page_detail_url(workspace, project, parent.id))
        assert del_unarchived.status_code == status.HTTP_400_BAD_REQUEST
        assert "The page should be archived before deleting" in del_unarchived.data["error"]

        # Archive cascades to descendants and clears favorites
        archive_resp = api_key_client.post(_page_archive_url(workspace, project, parent.id))
        assert archive_resp.status_code == status.HTTP_200_OK
        assert archive_resp.data["archived_at"]
        parent.refresh_from_db()
        child.refresh_from_db()
        assert parent.archived_at is not None
        assert child.archived_at is not None
        assert not UserFavorite.objects.filter(entity_identifier=parent.id, entity_type="page").exists()

        # Unarchiving a child while parent is archived detaches the child
        unarchive_child = api_key_client.delete(_page_archive_url(workspace, project, child.id))
        assert unarchive_child.status_code == status.HTTP_204_NO_CONTENT
        child.refresh_from_db()
        assert child.archived_at is None
        assert child.parent_id is None

        # Re-attach child to test delete detaching children
        child.parent = parent
        child.save(update_fields=["parent"])

        # Delete archived parent succeeds and detaches children + cleans recent visits
        del_resp = api_key_client.delete(_page_detail_url(workspace, project, parent.id))
        assert del_resp.status_code == status.HTTP_204_NO_CONTENT
        assert not Page.objects.filter(pk=parent.id).exists()
        child.refresh_from_db()
        assert child.parent_id is None
        assert not UserRecentVisit.objects.filter(entity_identifier=parent.id, entity_name="page").exists()


@pytest.mark.contract
@pytest.mark.django_db
class TestProjectPagePermissionsAndScoping:
    def test_cross_project_and_soft_deleted_link_return_404(
        self, api_key_client, workspace, project, other_project, create_user
    ):
        other_page = _make_page(workspace, other_project, create_user, name="Other")
        resp = api_key_client.get(_page_detail_url(workspace, project, other_page.id))
        assert resp.status_code == status.HTTP_404_NOT_FOUND

        removed_page = _make_page(workspace, project, create_user, name="Removed")
        ProjectPage.objects.filter(project=project, page=removed_page).delete()
        resp_removed = api_key_client.get(_page_detail_url(workspace, project, removed_page.id))
        assert resp_removed.status_code == status.HTTP_404_NOT_FOUND

    def test_private_page_hidden_from_other_users_including_admins(
        self, api_key_client, workspace, project, member_user
    ):
        private_page = _make_page(
            workspace, project, member_user, name="Secret", access=Page.PRIVATE_ACCESS
        )
        detail_url = _page_detail_url(workspace, project, private_page.id)
        archive_url = _page_archive_url(workspace, project, private_page.id)

        assert api_key_client.get(detail_url).status_code == status.HTTP_404_NOT_FOUND
        assert api_key_client.put(detail_url, {"name": "Hack"}, format="json").status_code == status.HTTP_404_NOT_FOUND
        assert api_key_client.post(archive_url).status_code == status.HTTP_404_NOT_FOUND
        assert api_key_client.delete(detail_url).status_code == status.HTTP_404_NOT_FOUND

    def test_non_owner_member_cannot_change_access_archive_unarchive_or_delete(
        self, workspace, project, create_user, member_user
    ):
        page = _make_page(workspace, project, create_user, name="Owner Page")
        member_client = _client_for(member_user)
        detail_url = _page_detail_url(workspace, project, page.id)
        archive_url = _page_archive_url(workspace, project, page.id)

        # Member can edit public page content/title
        with mock.patch("plane.api.views.page.page_transaction"):
            ok_resp = member_client.put(detail_url, {"name": "Edited by Member"}, format="json")
        assert ok_resp.status_code == status.HTTP_200_OK

        # Member cannot change access
        access_resp = member_client.patch(detail_url, {"access": Page.PRIVATE_ACCESS}, format="json")
        assert access_resp.status_code == status.HTTP_403_FORBIDDEN

        # Member cannot archive, unarchive, or delete someone else's page
        assert member_client.post(archive_url).status_code == status.HTTP_403_FORBIDDEN
        Page.objects.filter(pk=page.id).update(archived_at=timezone.now().date())
        assert member_client.delete(archive_url).status_code == status.HTTP_403_FORBIDDEN
        assert member_client.delete(detail_url).status_code == status.HTTP_403_FORBIDDEN

    def test_workspace_admin_project_member_can_archive_and_delete(self, workspace, project, member_user):
        page = _make_page(workspace, project, member_user, name="Member Page")
        ws_admin = _make_user(workspace, project, ADMIN, MEMBER)
        ws_admin_client = _client_for(ws_admin)

        assert ws_admin_client.post(_page_archive_url(workspace, project, page.id)).status_code == status.HTTP_200_OK
        assert (
            ws_admin_client.delete(_page_detail_url(workspace, project, page.id)).status_code
            == status.HTTP_204_NO_CONTENT
        )

    def test_guest_visibility_and_write_restrictions(self, workspace, project, create_user, guest_user):
        foreign_page = _make_page(workspace, project, create_user, name="Admin Public")
        own_page = _make_page(workspace, project, guest_user, name="Guest Own")
        guest_client = _client_for(guest_user)

        # Restricted guest (guest_view_all_features=False) sees only own pages
        list_resp = guest_client.get(_pages_url(workspace, project))
        assert list_resp.status_code == status.HTTP_200_OK
        assert list_resp.data["total_count"] == 1
        assert [str(r["id"]) for r in list_resp.data["results"]] == [str(own_page.id)]

        assert guest_client.get(_page_detail_url(workspace, project, own_page.id)).status_code == status.HTTP_200_OK
        assert (
            guest_client.get(_page_detail_url(workspace, project, foreign_page.id)).status_code
            == status.HTTP_404_NOT_FOUND
        )

        # Guest cannot mutate
        assert (
            guest_client.post(
                _pages_url(workspace, project), {"name": "Nope", "description_html": "<p>x</p>"}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            guest_client.put(
                _page_detail_url(workspace, project, own_page.id), {"name": "Nope"}, format="json"
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # With guest_view_all_features=True, guest can read public foreign pages
        project.guest_view_all_features = True
        project.save(update_fields=["guest_view_all_features"])
        assert (
            guest_client.get(_page_detail_url(workspace, project, foreign_page.id)).status_code == status.HTTP_200_OK
        )

    def test_non_member_denied(self, workspace, project, create_user):
        page = _make_page(workspace, project, create_user)
        stranger = _make_user(workspace, project, MEMBER, None)
        stranger_client = _client_for(stranger)

        assert stranger_client.get(_pages_url(workspace, project)).status_code == status.HTTP_403_FORBIDDEN
        assert (
            stranger_client.get(_page_detail_url(workspace, project, page.id)).status_code == status.HTTP_403_FORBIDDEN
        )
