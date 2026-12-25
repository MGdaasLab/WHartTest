from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from wharttest_contracts import ComposedRow, ExplainStep, Patch, Profile


def load_profile(path: Path) -> Profile:
    """Load a Solution Pack / Profile from JSON or YAML."""
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yml", ".yaml"):
        raw = yaml.safe_load(text)
        return Profile.model_validate(raw)
    return Profile.model_validate_json(text)


def compose_profile(
    profile: Profile,
    overrides: tuple[Patch, ...] = (),
    *,
    package_patches: tuple[Patch, ...] = (),
    tenant_patches: tuple[Patch, ...] = (),
    project_patches: tuple[Patch, ...] = (),
    runtime_patches: tuple[Patch, ...] = (),
) -> list[ComposedRow]:
    """5-layer composition engine (CONTRACTS-v1 C5).

    Cascade order:
      1. package_default (wharttest.patch.yml)
      2. profile (bundles + profile.patches)
      3. tenant_policy
      4. project_patch
      5. runtime_override (--patch / overrides)

    Config semantics: whole-dict replacement (no deep merge).
    """
    rows: list[ComposedRow] = []

    def find(row_id: str) -> ComposedRow | None:
        return next((row for row in rows if row.id == row_id), None)

    def apply_patches(patches: tuple[Patch, ...], default_layer: str) -> None:
        for patch in patches:
            layer = patch.layer if patch.layer != "patch" else default_layer
            for inserted in patch.insert:
                row_id = inserted.id or inserted.name or ""
                if not row_id:
                    continue
                existing = find(row_id)
                if existing:
                    existing.config = dict(inserted.config)
                    existing.disabled = bool(inserted.disabled)
                    existing.config_source_layer = layer
                    existing.disabled_source_layer = layer
                    existing.history.append(
                        ExplainStep(
                            layer=layer,
                            action="insert",
                            config=dict(inserted.config),
                            disabled=bool(inserted.disabled),
                        )
                    )
                    continue
                rows.append(
                    ComposedRow(
                        id=row_id,
                        config=dict(inserted.config),
                        disabled=bool(inserted.disabled),
                        source="insert",
                        config_source_layer=layer,
                        disabled_source_layer=layer,
                        history=[
                            ExplainStep(
                                layer=layer,
                                action="insert",
                                config=dict(inserted.config),
                                disabled=bool(inserted.disabled),
                            )
                        ],
                    )
                )
            if not patch.id:
                continue
            target = find(patch.id)
            if not target:
                continue
            if patch.config is not None:
                target.config = dict(patch.config)
                target.config_source_layer = layer
                target.history.append(
                    ExplainStep(layer=layer, action="override_config", config=dict(patch.config))
                )
            if patch.disabled is not None:
                target.disabled = patch.disabled
                target.disabled_source_layer = layer
                target.history.append(
                    ExplainStep(layer=layer, action="override_disabled", disabled=patch.disabled)
                )

    # Layer 1: Package default patches
    apply_patches(package_patches, "package_default")

    # Layer 2a: Profile bundles
    for bundle in profile.bundles:
        existing = find(bundle.id)
        if existing:
            if bundle.config:
                existing.config = dict(bundle.config)
                existing.config_source_layer = f"profile:{profile.name}:bundle"
            existing.history.append(
                ExplainStep(
                    layer=f"profile:{profile.name}:bundle",
                    action="bundle",
                    config=dict(bundle.config),
                    disabled=False,
                )
            )
        else:
            rows.append(
                ComposedRow(
                    id=bundle.id,
                    config=dict(bundle.config),
                    disabled=False,
                    source="bundle",
                    config_source_layer=f"profile:{profile.name}:bundle",
                    disabled_source_layer=f"profile:{profile.name}:bundle",
                    history=[
                        ExplainStep(
                            layer=f"profile:{profile.name}:bundle",
                            action="bundle",
                            config=dict(bundle.config),
                            disabled=False,
                        )
                    ],
                )
            )

    # Layer 2b: Profile patches
    apply_patches(tuple(profile.patches), f"profile:{profile.name}:patch")

    # Layer 3: Tenant policy patches
    apply_patches(tenant_patches, "tenant_policy")

    # Layer 4: Project patches
    apply_patches(project_patches, "project_patch")

    # Layer 5: Runtime overrides / --patch
    apply_patches((*overrides, *runtime_patches), "runtime_override")

    return rows


def explain_composition(
    profile: Profile,
    overrides: tuple[Patch, ...] = (),
    *,
    package_patches: tuple[Patch, ...] = (),
    tenant_patches: tuple[Patch, ...] = (),
    project_patches: tuple[Patch, ...] = (),
    runtime_patches: tuple[Patch, ...] = (),
) -> dict[str, Any]:
    """Generate `compose --explain` output showing final values and layer provenance."""
    rows = compose_profile(
        profile,
        overrides,
        package_patches=package_patches,
        tenant_patches=tenant_patches,
        project_patches=project_patches,
        runtime_patches=runtime_patches,
    )
    return {
        "profile": profile.name,
        "layers": [
            "package_default",
            f"profile:{profile.name}:bundle",
            f"profile:{profile.name}:patch",
            "tenant_policy",
            "project_patch",
            "runtime_override",
        ],
        "rows": [
            {
                "id": row.id,
                "disabled": row.disabled,
                "disabledSource": row.disabled_source_layer,
                "config": row.config,
                "configSource": row.config_source_layer,
                "source": row.source,
                "history": [step.model_dump(exclude_none=True) for step in row.history],
            }
            for row in rows
        ],
    }
