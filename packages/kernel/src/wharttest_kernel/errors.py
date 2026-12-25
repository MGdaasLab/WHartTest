from __future__ import annotations


class KernelError(Exception):
    """Base error for WHartTest microkernel."""

    def __init__(self, code: str, message: str, plugin_id: str | None = None):
        super().__init__(f"[{code}] {message}" if not plugin_id else f"[{code}] ({plugin_id}) {message}")
        self.code = code
        self.message = message
        self.plugin_id = plugin_id


class ServiceConflict(KernelError):
    """Raised when a plugin attempts to provide a service name already registered."""

    def __init__(self, service_name: str, existing_owner: str, new_owner: str):
        super().__init__(
            "service_conflict",
            f"service {service_name!r} already provided by {existing_owner!r}",
            plugin_id=new_owner,
        )
        self.service_name = service_name
        self.existing_owner = existing_owner


class ContributionConflict(KernelError):
    """Raised when (point, id) is registered more than once."""

    def __init__(self, point: str, contribution_id: str, existing_owner: str, new_owner: str):
        super().__init__(
            "contribution_conflict",
            f"contribution ({point!r}, {contribution_id!r}) already registered by {existing_owner!r}",
            plugin_id=new_owner,
        )
        self.point = point
        self.contribution_id = contribution_id


class ManifestError(KernelError):
    """Raised when manifest validation or dual-source verification fails."""

    def __init__(self, message: str, plugin_id: str | None = None):
        super().__init__("manifest_invalid", message, plugin_id=plugin_id)


class ActivationError(KernelError):
    """Raised when a required plugin fails or times out during activation."""

    def __init__(self, plugin_id: str, reason_code: str, message: str):
        super().__init__(reason_code, message, plugin_id=plugin_id)
        self.reason_code = reason_code


class CapabilityDeniedError(KernelError):
    """Raised when a plugin invokes a capability not granted in its manifest/token."""

    def __init__(self, plugin_id: str, capability: str):
        super().__init__(
            "capability_denied",
            f"plugin {plugin_id!r} is not granted capability {capability!r}",
            plugin_id=plugin_id,
        )
        self.capability = capability
