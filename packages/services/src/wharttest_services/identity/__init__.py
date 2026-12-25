"""L1 Core Identity, Tenant, Project, Auth, Session, MFA, SSO & API Key Service (`wharttest_services.identity`).

Submodule layout:
- ``common``: constants, password/TOTP primitives, and request-level ``RequestIdentityContext`` ContextVar.
- ``base``: ``IdentityBaseMixin`` — instance bootstrap, ``current_*`` properties, org/session invariants, and the
  user-action → permission-point table (``USER_ACTION_PERMISSIONS``, the single gate for user management writes).
- ``auth``: ``IdentityAuthMixin`` — login, session, lockout, MFA, SSO, system config, and API keys.
- ``users_orgs``: ``IdentityUsersOrgsMixin`` — users, organizations, CSV exports, and notification snapshots.
- ``roles_permissions``: ``IdentityRolesPermissionsMixin`` — roles, permission matrix, principals, and UI capabilities.
- ``projects``: ``IdentityProjectsMixin`` — project CRUD, RLS visibility, policies, node allowlists, and members.

``CoreIdentityService`` is defined directly in this ``__init__.py`` so ``CoreIdentityService.__module__``
remains ``"wharttest_services.identity"`` for 100% forward and backward L1 pickle snapshot compatibility.
"""

from __future__ import annotations

from wharttest_contracts import (
    ApiKeyRecord,
    OrganizationRecord,
    Project,
    ProjectMember,
    RoleRecord,
    SsoProviderConfig,
)

from .auth import IdentityAuthMixin
from .base import USER_ACTION_PERMISSIONS, IdentityBaseMixin
from .common import (
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_ORGANIZATION_CODE,
    DEFAULT_ORGANIZATION_ID,
    DEFAULT_ORGANIZATION_NAME,
    GRANULAR_WRITE_CAPABILITIES,
    PERMISSION_MENU_ORDER,
    PROJECT_VISIBILITY_SCOPE,
    RESERVED_PROJECT_KEYS,
    RETAINED_LEGACY_PERMISSIONS,
    ROLES_CATALOG,
    RequestIdentityContext,
    bind_request_context,
    compute_totp,
    current_request_context,
    hash_password,
    permission_menu,
    reset_request_context,
    verify_password,
)
from .projects import IdentityProjectsMixin
from .roles_permissions import IdentityRolesPermissionsMixin
from .users_orgs import IdentityUsersOrgsMixin


class CoreIdentityService(
    IdentityBaseMixin,
    IdentityAuthMixin,
    IdentityUsersOrgsMixin,
    IdentityRolesPermissionsMixin,
    IdentityProjectsMixin,
):
    """L1 Core Identity, Tenant, Project, Auth, Session, MFA, SSO & API Key Service (CONTRACTS-v1 C3)."""


__all__ = [
    "ApiKeyRecord",
    "CoreIdentityService",
    "DEFAULT_ADMIN_USER_ID",
    "DEFAULT_ORGANIZATION_CODE",
    "DEFAULT_ORGANIZATION_ID",
    "DEFAULT_ORGANIZATION_NAME",
    "GRANULAR_WRITE_CAPABILITIES",
    "OrganizationRecord",
    "PERMISSION_MENU_ORDER",
    "PROJECT_VISIBILITY_SCOPE",
    "Project",
    "ProjectMember",
    "RESERVED_PROJECT_KEYS",
    "RETAINED_LEGACY_PERMISSIONS",
    "ROLES_CATALOG",
    "RequestIdentityContext",
    "RoleRecord",
    "SsoProviderConfig",
    "USER_ACTION_PERMISSIONS",
    "bind_request_context",
    "compute_totp",
    "current_request_context",
    "hash_password",
    "permission_menu",
    "reset_request_context",
    "verify_password",
]
