"""English metadata for built-in AgentScope tools shown in Tool Approval (zh source lives in each tool spec).

Only display metadata is translated here; tool names, modes, risk levels and permissions remain the
Chinese source-of-truth used by policy evaluation and persistence.
"""

from __future__ import annotations

BUILTIN_TOOL_METADATA_EN: dict[str, dict[str, str]] = {
    "wharttest__quickchat_get_config": {
        "description": "Inspect the current account's quick-chat entry mode, available avatars, individual avatar source, and supported 2D/3D avatar rendering capabilities.",
    },
    "wharttest__quickchat_set_avatar": {
        "description": "Set or customize the current account's quick-chat entry avatar (SVG animation, CSS 3D / Canvas / WebGL 3D, or image).",
    },
    "wharttest__memory_list": {
        "description": "List the current account's personal long-term memories (filename, type, recall notes); memories are isolated per user.",
    },
    "wharttest__memory_read": {
        "description": "Read the full content of one long-term memory by memory ID or filename.",
    },
    "wharttest__memory_upsert": {
        "description": "Save or update a long-term memory (user role preferences, working habits/corrections, project conventions, or reference links).",
    },
    "wharttest__memory_delete": {
        "description": "Delete/forget an outdated long-term memory or one the user asked to forget.",
    },
    "wharttest__wakeup_list": {
        "description": "List the current user's proactive wakeup rules (one-off timers, cron schedules, repository sync, version changeset updates).",
    },
    "wharttest__wakeup_upsert": {
        "description": "Create or update a proactive wakeup rule (one-off once, cron, repo sync, version change) that pushes to the main session when due.",
    },
    "wharttest__wakeup_delete": {
        "description": "Delete one proactive wakeup rule for the current user.",
    },
    "wharttest__subagent_run": {
        "description": "Dispatch a controlled subagent in an isolated context for research, analysis, or review (parallel dispatch supported; read-only by default, cannot bypass approvals or nest recursively).",
    },
    "wharttest__list_accessible_projects": {
        "description": "List projects accessible to the current user and each project's authorized plugin AI tools, external MCP servers, and Skills.",
    },
    "wharttest__projects_list": {
        "description": "List projects accessible to the current account (including archived, with status) and mark the current workspace.",
    },
    "wharttest__projects_switch": {
        "description": "Switch the current account's workspace to a specified project (archived projects excluded); only changes the navigation pointer, not business data.",
    },
    "wharttest__nodes_list": {
        "description": "List execution nodes visible to the current account (public plus own private nodes), including nodeId, name, online/offline status, OS, arch, scope, and capabilities (e.g. http/shell/fs). Call before specifying nodeId in API or UI automation tools.",
    },
    "wharttest__project_environments": {
        "description": "Read current project environment config: environments (name/base URL/default), global and environment variables (plaintext), header names, function names, DB secret reference names, and per-environment test accounts (username/password/role, intentionally plaintext); header values, function bodies, and DB secret values are never returned.",
    },
    "wharttest__project_versions_list": {
        "description": "List current project versions (ID/name/notes/status/anchor count) and mark the latest non-archived default version; verify the actual version before operating on APIs, cases, suites, or runs.",
    },
    "wharttest__project_create": {
        "label": "Project Management · Create project",
        "description": "Create a new blank project (requires project.create): pass name (required) and optional key/description/testingNotes/template; returns the real projectId and summary. Omit key to let the server generate one; duplicate or reserved keys return a readable error. Call wharttest__projects_switch afterwards to switch workspace.",
    },
    "wharttest__project_version_create": {
        "description": "Create a new in-progress project version (requires project.version.manage); useful when missing versions block API/case/UI suite persistence.",
    },
    "wharttest__project_environment_save": {
        "description": "Create or update a project execution environment (name/base URL/default flag/plaintext variables/test accounts/skip TLS; requires project.environment.manage); leaves existing headers, functions, and DB secrets untouched and returns outbound allowlist and TLS preflight warnings.",
    },
    "wharttest__project_environment_delete": {
        "description": "Delete a specified project execution environment (requires project.environment.manage, always asks approval); deleting the default promotes the newest remaining environment.",
    },
    "wharttest__project_outbound_allowlist_add": {
        "description": "Append domains/IPs/CIDRs to the project outbound allowlist (policy.outbound.allowedTargets; requires project.policy.manage, always asks approval); never removes or modifies existing entries.",
    },
    "wharttest__project_repos_list": {
        "description": "List the code repositories configured on the current project (repo ID/name/URL/description/sync status/anchored versions); tells whether the project is connected to source code, so APIs, enum values, and business error codes can be completed from it. Read-only.",
    },
    "wharttest__project_repo_tree": {
        "description": "Read-only browse or search (by path prefix/keyword) of a project repository's file tree (Git protocol v2 only, no file contents) to quickly locate API routes, controllers, DTOs, enums, and error-code sources. Read-only.",
    },
    "wharttest__project_repo_read_file": {
        "description": "Read-only fetch of a line range from a source file in a project repository (paged by startLine/maxLines) to extract full API definitions, parameter validation, enum values, permission annotations, and business error codes (never logged). Read-only.",
    },
    "wharttest__project_version_changeset": {
        "description": "Read-only fetch of a project version's changeset (commit list + changed file paths, optionally compared against baseVersionId) for code impact analysis and regression scoping. Read-only.",
    },
    "wharttest__project_commit_changes": {
        "description": "Read-only fetch of changed files and unified diffs for a single repository commit via the Outbound fetch lane (diff only returned to the caller, never logged) to pinpoint affected routes, requirements, and shared modules. Read-only.",
    },
    "wharttest__skill_read_file": {
        "description": "Read reference docs, templates, or script source from an enabled Skill package in the current session by relative path (read-only).",
    },
    "wharttest__skill_sync_to_node": {
        "description": "Deliver the current session's available Skill package scripts and assets to the target execution node's controlled workspace.",
    },
    "wharttest__skill_store_search": {
        "description": "Search the SkillHub store by keyword for installable skills (skillId/name/summary/latest version/author, max 20).",
    },
    "wharttest__skill_install": {
        "description": "Install a Skill from the store by skillId (high-impact write, asks approval; defaults to private, existing skill keeps its scope unless specified; effective next turn).",
    },
    "wharttest__skill_uninstall": {
        "description": "Uninstall an installed Skill by skillId (high-impact write, asks approval; private skills deletable by owner, public requires admin, invisible returns 404).",
    },
    "wharttest__plugin_get_contract_guide": {
        "description": "Get WHartTest 3.0 plugin development guidelines, wharttest.plugin.yaml template, host Slot list, and minimal T1 worker / T2 bridge examples.",
    },
    "wharttest__runtime_list_dependencies": {
        "description": "Inspect the isolated plugin virtualenv's Python version, custom packages, and base host packages.",
    },
    "wharttest__plugin_list": {
        "description": "List installed local plugins (including historical versions) and in-progress plugin drafts.",
    },
    "wharttest__plugin_list_exports": {
        "description": "List open interfaces declared by installed plugins (data/action class, read/write permission, input/output schemas, and safe integration snippets). Call before building cross-plugin integrations.",
    },
    "wharttest__plugin_read_files": {
        "description": "Read the file list and source of a plugin draft or installed local source plugin for analysis or iteration.",
    },
    "wharttest__plugin_draft_write": {
        "description": "Create or batch write/delete files in the isolated draft workspace (never touches installed plugins).",
    },
    "wharttest__plugin_draft_validate_and_test": {
        "description": "Validate draft manifest, check Python syntax, run T1 worker smoke tests in an isolated sandbox, and generate a live preview card (high-risk write, asks approval).",
    },
    "wharttest__plugin_install_draft": {
        "description": "Package, install/upgrade, and enable a validated plugin draft (high-risk write, asks approval).",
    },
    "wharttest__plugin_rollback": {
        "description": "Roll back an installed plugin to its previous version snapshot and reactivate it (high-risk write, asks approval).",
    },
    "wharttest__plugin_uninstall": {
        "description": "Disable and uninstall a specified local plugin (high-risk write, asks approval).",
    },
    "Read": {
        "description": "Read a file within the target execution node's authorized workspace (Path Jail).",
    },
    "NodeListDir": {
        "description": "List files and subdirectories within the target execution node's authorized workspace.",
    },
    "Write": {
        "description": "Create or overwrite a file in the target execution node's authorized workspace.",
    },
    "Edit": {
        "description": "Precisely replace and edit file content in the target execution node's authorized workspace.",
    },
    "Bash": {
        "description": "Run a shell command on Linux / macOS / trusted-OS execution nodes (asks approval by default).",
    },
    "PowerShell": {
        "description": "Run a PowerShell command on Windows execution nodes (asks approval by default).",
    },
    "wharttest__ui_case_generate": {
        "label": "UI Automation · Generate cases",
        "description": "Generate UI automation cases from a test goal or reference case and persist them: first probe the real page on the selected node (captures interactive elements, falls back to prompt-only generation; environment URL/accounts are read via get_environment and never invented), then assemble prompt → one-shot model → parse/validate → create cases (skip duplicate names, max 20). Page probe requires environmentId + nodeId; provide goal or caseIds. Write op, asks approval.",
    },
    "wharttest__ui_locator_fix": {
        "label": "UI Automation · Fix locator",
        "description": "Generate a Playwright locator from element intent and optional DOM snapshot and write it back to a UI case step: assemble prompt → one-shot model → validate strategy → update step locator. Write op, asks approval.",
    },
    "wharttest__ui_case_repair": {
        "label": "UI Automation · Repair failed case & rerun",
        "description": "Automatically repair a failed UI automation case and rerun to verify (write, asks approval): each call runs one round of aggregate failure context + case → model structured repair plan (may change locators/step params/assertions, add/remove steps, preserve intent) → write back → rerun → return result. If still failing, call again; max 3 rounds per runId:caseId, then reports honestly.",
    },
    "wharttest__ui_goal_suggest": {
        "label": "UI Automation · Suggest execution goal",
        "description": "Generate a whart-ui execution goal suggestion for a UI case (generation only, no persistence, asks approval): latest case content or editor draft → prompt → one-shot model → validate → fill the handoff placeholder for the editor to poll; user decides save. Provide caseId or caseCode, or omit both for draft.",
    },
    "wharttest__ui_locator_suggest": {
        "label": "UI Automation · Recommend locator",
        "description": "Recommend Playwright locators from element intent and optional DOM snapshot (generation only, no persistence, asks approval): prompt → model → validate → fill the handoff placeholder for the smart-locator dialog; user decides acceptance. intent is required unless filled by page handoff; modifies no case data.",
    },
    "wharttest__ui_case_edit": {
        "label": "UI Automation · Edit case",
        "description": "Edit an existing UI automation case from natural-language intent and persist it: read case → edit prompt → one-shot model → strict validation (action/locator/assertion allowlist) with diff summary → ai/apply-edit through store.update_case (keeps case code). One case per call. Write op, asks approval.",
    },
    "wharttest__ui_run_report": {
        "label": "UI Automation · Run report",
        "description": "Read a UI automation run report: status/total/passed/failed/errors/duration/engine/node/environment plus per-case result summaries (failure text truncated). Pass runId/runCode or latest; includeSteps=true adds failed step details. Read-only, no approval.",
    },
    "wharttest__ui_run_start": {
        "label": "UI Automation · Start run",
        "description": "Start a UI automation run: resolve case/suite codes or IDs to plugin IDs, assemble runs/start for the project's latest non-archived version (engine playwright/whart-ui, headless configurable). If nodeId is omitted: exactly one online node is used; multiple online nodes abort and return the list (ID+name) for user selection; none returns a readable error. Write op, asks approval.",
    },
    "wharttest__ui_goal_run": {
        "label": "UI Automation · AI goal run",
        "description": "Drive the whart-ui model directly in a real browser from a natural-language goal and persist a run record (no case needed): assemble runs/start-goal with goal (1–2000 chars), project environment (environmentId omitted uses isDefault=true via wharttest__project_environments), headless (default true), optional max model steps. Node selection matches ui_run_start: omitted uses a single online node, multiple abort with a list, zero errors. Returns the run record immediately; query with wharttest__ui_run_report. Write op, asks approval.",
    },
    "wharttest__ui_goal_generate": {
        "label": "UI Automation · Generate goal",
        "description": "Generate a whart-ui execution goal for a UI case and save it to the case (write, asks approval): latest case → prompt → model → validate (non-empty/length) → write whartUiGoal and clear stale flag. The whart-ui engine prefers the stored goal; failed runs mark it stale for regeneration. Provide caseId/caseCode; instruction is optional.",
    },
    "wharttest__ui_run_cancel": {
        "label": "UI Automation · Cancel run",
        "description": "Cancel an in-progress (queued/running) UI automation run: resolve runCode to runId then call runs/cancel; finished runs return a readable error. Write op, asks approval.",
    },
    "wharttest__ui_suite_save": {
        "label": "UI Automation · Save suite",
        "description": "Upsert a UI automation suite by name: resolve case codes/IDs (1–100), update an existing same-name suite's case list (stopOnFail keeps its current value) or create it; returns summary with created/updated. Write op, asks approval.",
    },
    "wharttest__ui_case_duplicate": {
        "label": "UI Automation · Duplicate case",
        "description": "Duplicate a UI automation case (copies steps/locators/variables): provide caseId or caseCode; default name is 'original (copy)', or pass newName. Write op, asks approval.",
    },
    "wharttest__ui_browser_open": {
        "label": "UI Automation · Open node browser",
        "description": "Open a persistent Playwright browser session (headed/headless) on the selected node and load the project environment start URL; returns exploreSessionId, live interactive elements verified by Playwright (with ref and locator), environment test accounts, and optional screenshot. Lets AI explore page-by-page and record executable UI cases.",
    },
    "wharttest__ui_browser_step": {
        "label": "UI Automation · Browser step",
        "description": "Perform one real Playwright action in the open node browser session (goto/click/dblclick/fill/type/clear/press/select/check/uncheck/hover/wait/scroll/assert/extract/screenshot/network/scan_apis). Captures and redacts triggered XHR/Fetch summaries; action='scan_apis' probes same-origin OpenAPI/Swagger docs and loaded frontend JS for static API paths into capturedApis; action='network' returns deduplicated capturedApis for the session. Other actions are recorded into the trace only on success (recordedStepIndex).",
    },
    "wharttest__ui_browser_save_case": {
        "label": "UI Automation · Save recorded case",
        "description": "Save the server-witnessed successful step trace (recordedStepIndex) from the node exploration session as an executable UI automation case: never invent elements/locators not verified in the node browser; use stepIndices to drop trial steps and stepNames to polish names; closes the exploration browser by default.",
    },
    "wharttest__ui_browser_close": {
        "label": "UI Automation · Close node browser",
        "description": "Close the specified node exploration browser session and clean its temp directory (also releases any casegen_job concurrency slot).",
    },
    "wharttest__requirement_generate": {
        "label": "Requirements · Generate",
        "description": "Generate requirement items from a requirement document body or goal and persist them: content first becomes a traceable requirement document; ai/prepare-split batches by module (max 12 batches per call, truncation explained in warnings), one-shot model + parse/validate per batch, each completed module persisted immediately via modules/apply-ai-split; a failed batch doesn't invalidate persisted ones. Remote MCP returns an async handle immediately (poll with wharttest__requirement_job_get). Write op, asks approval.",
    },
    "wharttest__requirement_job_get": {
        "label": "Requirements · Get generation job",
        "description": "Check progress or final result of an async requirement generation job returned by wharttest__requirement_generate on the remote MCP channel: pass jobId; running returns progress and elapsed time, completed/failed returns the final result or error.",
    },
    "wharttest__requirement_document_import": {
        "label": "Requirements · Import document",
        "description": "Import a new requirement document (write op, asks approval): pass content (text converted to a file by the tool) or filename + fileBase64 (md/txt/pdf/docx, max 20 MB); optional name/docType/versionLabel/projectVersionId/changeNote and auto-split switches. Returns documentId/versionId and created module/requirement counts without calling a model; use wharttest__requirement_generate with documentId to split requirements.",
    },
    "wharttest__requirement_document_upload_version": {
        "label": "Requirements · Upload document revision",
        "description": "Upload a new revision for an existing requirement document (write op, asks approval): documentId is required; pass content or filename + fileBase64; returns new versionId, change ratio/kind and added/deleted/refreshed module counts. No model split is called; use wharttest__requirement_generate with documentId for incremental requirement splitting.",
    },
    "wharttest__requirement_view": {
        "label": "Requirements · View",
        "description": "View requirement items in the current project: with id (or code) return one item's detail (including acceptance criteria); otherwise search/paginate by keyword/module/priority/review status/project version.",
    },
    "wharttest__requirement_edit": {
        "label": "Requirements · Edit",
        "description": "Update requirement item fields by id (title/description/acceptance criteria/priority/review status/assignee/tags/document+module/project version). Only provided fields are forwarded; plugin validation errors are returned verbatim. Write op, asks approval.",
    },
    "wharttest__requirement_delete": {
        "label": "Requirements · Delete",
        "description": "Permanently delete requirement items by ID (1–100 per call, together with their review records and change history; cannot be undone) and notify Test Cases to mark linked cases as 'requirement deleted'. Unknown or cross-project IDs are skipped and listed in missing; nothing is deleted when none exist. Destructive write op, asks approval; use the page's Archive to take items offline reversibly.",
    },
    "wharttest__requirement_review_view": {
        "label": "Requirements · View review report",
        "description": "View an existing AI review report and conclusions for a requirement document: score/conclusion/summary/checklist and issue list (stored per document, latest wins; long bodies truncated with note). Returns a readable 'no review report yet' when absent.",
    },
    "wharttest__requirement_review_generate": {
        "label": "Requirements · Review document",
        "description": "Run an AI review on a requirement document and persist it: prepare-doc-review prompt (enabled dimensions) → one-shot model → deterministic parse/save report and issue list; with dimensionId merges into the existing report per dimension (keeps other dimensions and handled issues); without dimensionId replaces the whole report; runs the dedupe chain after apply (ai/prepare-doc-dedupe → model → ai/parse-doc-dedupe); issueCount is the deduped visible count. Write op, asks approval.",
    },
    "wharttest__requirement_code_compare": {
        "label": "Requirements · Requirement-code compare",
        "description": "Compare requirements against code and document revisions and persist: prepare-req-code-compare prompt (incremental: chapter diffs between two document revisions plus the selected version pair's code changeset when a valid pair is given, otherwise document revisions only; full: cumulative changes since the baseline; code_only: code changes only) → one-shot model → compare/align/save deterministic parse. Write op, asks approval.",
    },
    "wharttest__requirement_diff_analysis": {
        "label": "Requirements · Document diff analysis",
        "description": "AI difference analysis between two requirement document revisions and persist: prepare-doc-diff-analysis feeds only the diff (chapters + changed lines) → one-shot model → compare/doc-diff/save per document × revision pair. Write op, asks approval.",
    },
    "wharttest__requirement_commit_impact": {
        "label": "Requirements · Commit impact analysis",
        "description": "Analyze per-commit code change impact and persist: get target version's commits vs baseline (optionally one commit), fetch each commit's file changes (including code diff) → prepare-commit-impact prompt → one-shot model → code/commit-impact/save; max 10 commits per call, per-commit failure doesn't abort the batch. Write op, asks approval.",
    },
    "wharttest__requirement_doc_dedupe": {
        "label": "Requirements · Dedupe review issues",
        "description": "AI dedupe/merge issues in an existing review report: prepare-doc-dedupe prompt → one-shot model (requires confidence per group) → conservative threshold filter (dubious IDs/low confidence only reported, not merged) → parse-doc-dedupe deterministic validation and persist. Returns merged count and details. Write op, asks approval.",
    },
    "wharttest__requirement_code_doc": {
        "label": "Requirements · Version change summary",
        "description": "Generate a code change summary between target and base project version (same path as POST /versions/{id}/changeset/doc): reads via GET first and reuses a fresh document (cache hit skips generation); only missing/expired generates, with weekly segment cache filling gaps and final doc saved once. Write op, asks approval.",
    },
    "wharttest__test_case_generate": {
        "label": "Test Cases · Generate cases",
        "description": "Generate functional test cases from requirement items and persist to the test-cases plugin: reuses the server-side generation executor (aiJobs driver=server) with a batch prompt/model loop, writing cases to pending review via plugin tools or JSON parse. Write op, asks approval.",
    },
    "wharttest__test_case_job_get": {
        "label": "Test Cases · Get generation job",
        "description": "Check progress or result of a test-case generation job (companion to the async handle from wharttest__test_case_generate): query by projectVersionId + jobId; running returns progress counts; terminal returns created cases/warnings; successful jobs are cleaned up after finishing, then use wharttest__test_case_list to verify.",
    },
    "wharttest__test_case_list": {
        "label": "Test Cases · List cases",
        "description": "List current project test cases: paginate/search by keyword/module/priority/review status/requirement; returns code/title/module/priority/review status/steps (omitting project version uses the latest non-archived version).",
    },
    "wharttest__test_case_get": {
        "label": "Test Cases · Case detail",
        "description": "Get full detail of one test case: provide caseId or caseCode; returns title/module/priority/preconditions/all steps/notes/tags and linked requirements.",
    },
    "wharttest__test_case_update": {
        "label": "Test Cases · Update case",
        "description": "Update an existing test case (write, asks approval): locate by caseId or caseCode, only change provided fields (title/module/priority/preconditions/steps/notes/linked requirements merge); duplicate title/steps against another case are rejected and the duplicate case is returned.",
    },
    "wharttest__api_testing_generate": {
        "label": "API Testing · Generate cases",
        "description": "Generate API test cases and persist to the api-testing plugin: apis mode creates API cases from selected APIs; cases mode creates scenario cases per selected test case (look up existing scenarios, update or add); reuses the server-side generation executor (aiJobs driver=server) with batch model turns—investigates existing entries first, then executes self-tests against the project environment and fixes failures. Write op, asks approval.",
    },
    "wharttest__api_testing_job_get": {
        "label": "API Testing · Get generation job",
        "description": "Check progress or result of an API case generation job (companion to the async handle from wharttest__api_testing_generate): query by projectVersionId (one row per owner × version); running returns progress; terminal returns counts/rejected list/model notes; successful jobs are cleaned up after finishing, then verify on the API testing plugin page.",
    },
    "wharttest__api_testing_import_apis": {
        "label": "API Testing · Import API definitions",
        "description": "Batch save/import API definitions into the current project's api-testing plugin (e.g., capturedApis from browser Playwright or an OpenAPI list), auto-dedupe by (method, path) and return persisted API IDs for use with wharttest__api_testing_generate, save_test_item, and save_scenario. Write op, asks approval.",
    },
    "wharttest__traceability_matrix": {
        "description": "Read-only aggregated four-layer test traceability matrix for the project: requirements → functional test cases → API cases/scenario cases → UI automation cases, plus latest finished API/UI run pass/fail summaries and uncovered requirements.",
    },
}
