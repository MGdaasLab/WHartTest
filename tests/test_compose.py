from __future__ import annotations

from wharttest_contracts import Bundle, Patch, PatchRow, Profile
from wharttest_kernel import compose_profile, explain_composition


def test_five_layer_composition_and_whole_config_replacement():
    # Layer 1: Package default patch
    pkg_patches = (
        Patch(
            insert=[
                PatchRow(
                    id="wharttest.module.functional",
                    config={"showCards": 1, "defaultPriority": "P2", "pkgOnlyKey": True},
                )
            ],
            layer="package_default",
        ),
    )

    # Layer 2: Profile bundles + profile patch
    profile = Profile(
        name="pack-test",
        bundles=[
            Bundle(id="wharttest.core.identity"),
            Bundle(id="wharttest.module.functional", config={"showCards": 2}),
            Bundle(id="wharttest.module.security"),
        ],
        patches=[
            Patch(id="wharttest.module.security", disabled=True),
        ],
    )

    # Layer 3: Tenant policy
    tenant_patches = (
        Patch(id="wharttest.module.security", disabled=False, layer="tenant_policy"),
    )

    # Layer 4: Project patch (whole-dict config replacement, not deep merge!)
    project_patches = (
        Patch(
            id="wharttest.module.functional",
            config={"showCards": 5},
            layer="project_patch",
        ),
    )

    # Layer 5: Runtime --patch override
    runtime_overrides = (
        Patch(
            insert=[PatchRow(id="com.customer.scanner", config={"timeout": 30})],
            layer="runtime_override",
        ),
    )

    rows = compose_profile(
        profile,
        runtime_overrides,
        package_patches=pkg_patches,
        tenant_patches=tenant_patches,
        project_patches=project_patches,
    )
    by_id = {r.id: r for r in rows}

    # Verify whole-dict config replacement (pkgOnlyKey is NOT retained)
    assert by_id["wharttest.module.functional"].config == {"showCards": 5}
    assert by_id["wharttest.module.functional"].config_source_layer == "project_patch"

    # Verify tenant policy re-enabled security module
    assert by_id["wharttest.module.security"].disabled is False
    assert by_id["wharttest.module.security"].disabled_source_layer == "tenant_policy"

    # Verify runtime insert
    assert by_id["com.customer.scanner"].source == "insert"
    assert by_id["com.customer.scanner"].config == {"timeout": 30}

    # Verify explain output
    explained = explain_composition(
        profile,
        runtime_overrides,
        package_patches=pkg_patches,
        tenant_patches=tenant_patches,
        project_patches=project_patches,
    )
    func_explain = next(r for r in explained["rows"] if r["id"] == "wharttest.module.functional")
    assert func_explain["configSource"] == "project_patch"
    assert len(func_explain["history"]) == 3
