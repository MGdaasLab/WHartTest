<div align="center">

<img src="./apps/web/src/assets/logo.svg" alt="WHartTest" width="96" />

# WHartTest

**Open-Source AI-Native Quality Engineering Platform · Native to MCP**

*Make every AI coding verifiable and every delivery trustworthy*

English | [简体中文](./README_CN.md)

[![Version](https://img.shields.io/badge/Version-3.0.0-0187e2)](./pyproject.toml)
[![License](https://img.shields.io/badge/License-WHartTest%20OSS%20(Apache%202.0%20%2B%20Additional%20Terms)-0187e2)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-14d071)](./pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-14d071)](./apps/server/pyproject.toml)
[![React](https://img.shields.io/badge/React-18%20%2B%20TypeScript-0187e2)](./apps/web/package.json)
[![MCP](https://img.shields.io/badge/MCP-OAuth%202.1%20%2B%20PAT-00a896)](./skills/wharttest-mcp/README.md)

[Overview](#overview) · [Verification Loop](#verification-loop) · [Core Capabilities](#core-capabilities) · [Architecture & Security](#architecture--security) · [Version Capability Boundaries](#version-capability-boundaries) · [Quick Start](#quick-start) · [FAQ](#faq) · [License & Commercial Inquiries](#license--commercial-inquiries)

</div>

<div align="center">

<img src="./docs/images/wharttest-3.0-promo.gif" alt="WHartTest 3.0 Product Overview Animated Preview" width="840" />

</div>

---

## Overview

**WHartTest — an open-source quality engineering platform for the AI Coding era**: built around AI agents, it connects **requirements, test cases, API testing, and UI automation** into one auditable verification loop.

Every AI code change automatically aligns with the requirement baseline, runs through regression verification, and leaves an auditable evidence chain — **every change is verifiable, every delivery is trustworthy**.

> **Open source & self-hosted**: The community edition is free and open source. Deploy it locally or on intranet servers; data, models, secrets, and evidence chains stay fully under your control.

---

## Problems We Solve

| Common Pain Point | How WHartTest Solves It |
| --- | --- |
| **Requirement drift**: fast iteration quickly outdates requirement baselines | Git changeset integration with **requirement–code mapping** incrementally identifies affected requirements for team confirmation, then backfills or archives them |
| **Fragmented assets**: requirements, test cases, API tests, and UI scripts scattered across tools | A full traceability chain linked by `REQ` IDs: requirement → functional case → API scenario → UI automation |
| **Tool silos**: after AI coding tools finish writing code, people still switch to a test workbench to run regressions | **Bidirectional MCP**: AI coding tools request verification directly, and failure attribution plus evidence are written back automatically for a fix-and-rerun loop |
| **Hard-to-audit results**: AI edits cases directly, fails silently, and lacks reviewable evidence | A unified **pending-review gate** with field-by-field acceptance; failures keep screenshots and DOM snapshots and produce auditable reports |

---

## Verification Loop

```text
  AI Coding tools / external agents
            │  ▲
  Bidirectional MCP │  │ failure attribution / evidence write-back
            ▼  │
  WHartTest verification hub (schedule cases · quality gates · archive evidence)
            │
            ▼ reverse WebSocket (zero inbound ports)
  wharttest-node execution nodes (web apps / API services / local policy lock)
            │
            ▼
  HTML reports · screenshots & DOM snapshots · pytest project export · traceability stored
```

1. **MCP call**: AI coding tools send verification requests over bidirectional MCP without leaving their workbench.
2. **Platform verification**: the verification hub schedules cases against the requirement baseline and runs Web and API regressions in isolated contexts through `wharttest-node`.
3. **Send back for rework**: when a gate fails, failure screenshots, DOM snapshots, and root-cause analysis are kept, and the failure details are returned to the agent to fix and rerun.
4. **Evidence write-back**: when verification passes, single-file reports, test cases, and the traceability chain are archived for a fully auditable trail.

---

## Core Capabilities

Features are plugins — the platform ships **4 core quality engineering business plugins** (plus an optional voice-input helper plugin), each can be enabled or disabled on demand:

| Business Plugin | Capabilities |
| --- | --- |
| **Requirements** | Import `.docx` / `.pdf` / `.md` / `.txt`, line-level diff for version upgrade impact, AI incremental decomposition and multi-dimensional review (0–100 score with deterministic verdict). Supports **requirement–code mapping**, weekly changeset summaries and read-only proactive wake-ups; backfill or archive after team confirmation |
| **Test Cases** | Case library linked to `REQ` IDs, AI batch draft generation; everything enters the **pending-review gate** first, with optimization suggestions and field-by-field acceptance while editing; Excel import/export and cross-version reuse by reference |
| **API Testing** | Parse OpenAPI 3 / Swagger 2 / cURL into API test items; multi-step scenario variable chaining, CSV data-driven runs, online debugging and background sequential regression with paginated result queries; reach intranet or localhost services through execution nodes |
| **UI Automation** | Natural-language drafting, real-browser exploration recording on nodes, and step orchestration (including `upload` file upload); runs in isolated Playwright (Chromium) contexts with self-healing primary/backup locator chains, failure screenshots and DOM snapshots, AI root-cause diagnosis with one-click confirmed write-back; exports self-contained single-file HTML reports and standard **`pytest`** projects |
| **Voice Input** | Local speech-to-text input helper (install dependencies as prompted on first use) |

> Beyond bundled plugins, **plugin self-development** is supported: enable **Plugin Development Mode** in chat to have AI create plugins on demand, or build with the [`plugin-devkit/`](./plugin-devkit/README.md) scaffold.

---

## Architecture & Security

- **Platform foundation + plugins as features**: the core provides RBAC, Git, secrets, and execution nodes; the agent execution layer is built on Alibaba's open-source **AgentScope**. Business plugins run independently with **T0 signed binary / T1 separate process / T2 sandboxed `iframe`** isolation.
- **Plugin self-development (AI-assisted + devkit)**:
  - **Chat-based creation**: click `+` at the bottom-left of the chat input to open **Plugin Development Mode**; describe the page, tools, metrics, or external system connections you want, and AI generates and mounts the plugin within controlled boundaries.
  - **Engineering with the devkit**: build on the bundled [`plugin-devkit/`](./plugin-devkit/README.md) (frontend scaffold, Python T1 backend template, SDK, and `create-wharttest-plugin` CLI).
  - **Secure interop & metrics**: new plugins can export/consume cross-plugin interfaces under 6 gates (`exports` / `consumes`), or feed project overview grid chart cards through `overview.metrics`; disabling or uninstalling never damages core primary data.
- **Open protocols**:
  - Inbound: remote HTTP / SSE MCP and OpenAI-compatible multi-model providers.
  - Outbound: a platform MCP Server that AI coding clients connect to via [`skills/wharttest-mcp/`](./skills/wharttest-mcp/README.md).
- **Single-binary execution node (`wharttest-node`)**:
  - Starts with zero arguments and connects to the control plane over a **reverse WebSocket**, requiring **no inbound ports**;
  - Locks directory allowlists, read-only / Shell switches, and high-risk command denylists locally on the node — the control plane cannot relax them remotely; running tasks can be cancelled at any time;
  - Covers `linux` (`amd64` / `arm64` / `loong64`), `darwin` (`amd64` / `arm64`), and `windows` (`amd64` / `arm64`).
- **Default-deny and end-to-end security**:
  - Default deny, outbound allowlist, cloud metadata network blocking, and DNS rebinding protection;
  - Strict Origin checks, encrypted write-only secrets, and full-chain redaction;
  - SSO, operation audit logs (`oplogs`), and model request logs.
- **Observability & notifications**: the project overview offers a **12-column free-form grid** dashboard; built-in in-app, email, and webhook notifications; repository and version events can trigger read-only proactive wake-ups.

---

## Version Capability Boundaries

Boundaries verified against the current release (3.0.0):

| Capability | Supported | Not Supported |
| --- | --- | --- |
| Repository reading | Git Smart HTTP, multi-repo anchors, changesets and single-commit diffs | SSH transport, proxy outbound |
| Document import | `.docx` / `.pdf` (with text layer) / `.md` / `.txt` | Scanned OCR, legacy `.doc` |
| External MCP access | Remote HTTP / SSE, platform outbound MCP Server | Local `stdio` |
| UI automation execution | Chromium background sequential execution; 1 active task per project; cross-project concurrency default **4** (`WHARTTEST_UI_MAX_CONCURRENT_RUNS` configurable `1–8`) | Scheduled runs, case-level parallelism within one task |
| UI automation interactions | Rich actions (including `upload`, single file ≤ 8 MiB) and 13 assertions, primary/backup locator self-healing, step screenshots and chunked Trace playback | Complex drag-and-drop / native OS dialogs, etc. |
| AI-generated UI cases | `wharttest__ui_case_generate` page exploration + **async** real-browser verification (default `300s`, configurable `10–600s`), ≤ 20 references per batch, ≤ 20 generated per run | Requires an online execution node and a target address inside the outbound allowlist |

---

## Quick Start

Deploy locally or on an intranet server with Docker Compose:

```bash
git clone https://github.com/MGdaasLab/WHartTest.git
cd WHartTest
cp .env.example .env
docker compose up -d --build
```

After startup, open **http://localhost:8080** (for team deployments replace `localhost` with your server IP or domain):

- Default admin account: `admin@admin.com`
- Default password: `123456`

> **Security reminder**: change the admin password immediately after first login.

### 3 Things to Do After Login

1. **Change the default password**, invite team members as needed, and assign project roles.
2. **Connect a model**: add a cloud OpenAI-compatible model or an on-prem model under "AI → Model Configuration".
3. **Connect execution nodes and MCP** (optional): start `wharttest-node` on execution machines and connect your AI coding tools per [`skills/wharttest-mcp/`](./skills/wharttest-mcp/README.md).

### Common Maintenance Commands

```bash
# Stop services (data is preserved)
docker compose down

# Pull a new release and rebuild
git pull && docker compose up -d --build
```

---

## FAQ

<details>
<summary><b>1. How does WHartTest work with AI coding tools?</b></summary>
<br />
Through the built-in outbound MCP Server and companion skill <a href="./skills/wharttest-mcp/README.md"><code>skills/wharttest-mcp/</code></a>, AI coding tools can read requirement acceptance criteria, sync APIs and changesets, trigger regression verification, and bring failure reasons back for fixes.
</details>

<details>
<summary><b>2. Can it work without existing requirement documents?</b></summary>
<br />
Yes. With the built-in "full exploratory automated testing" flow, provide the login URL, account, and password; AI explores real pages through a browser, captures APIs, generates layered test cases, runs them in layers, and delivers a report.
</details>

<details>
<summary><b>3. Are data, APIs, and secrets secure?</b></summary>
<br />
The community edition supports fully self-hosted deployment with data and evidence kept on your own servers. Sensitive secrets are encrypted and write-only; outbound access is governed by default-deny and per-project allowlists; nodes lock security policies locally; and the whole chain is redacted and audit-logged.
</details>

<details>
<summary><b>4. What if the page fails to load or a plugin is unresponsive?</b></summary>
<br />
Make sure Docker is running and port 8080 is free. First startup initializes the database and bundled plugins, so wait a minute or two and refresh; if it still fails, attach the page message or startup logs in an issue.
</details>

---

## Contributing & Feedback

- Found a bug or have an improvement? Please open an **Issue** (screenshots or reproduction steps help).
- Contributions of code, docs, or plugins via **Pull Request** are welcome.
- Related docs: [`docs/`](./docs) · [`plugin-devkit/`](./plugin-devkit/README.md) · [`bundled-plugins/ui-automation/README.md`](./bundled-plugins/ui-automation/README.md) · [`skills/wharttest-mcp/`](./skills/wharttest-mcp/README.md)

---

## License & Commercial Inquiries

WHartTest is licensed under the **[WHartTest Open Source License](./LICENSE)** (bilingual English & Chinese), built on **Apache License 2.0** with additional commercial terms:

1. **Free Below Scale Thresholds**: Personal use and non-commercial research (academic research, benchmarking, evaluation, and teaching) are always exempt. Businesses and organizations may also use WHartTest freely—both internally and to provide products or services to third parties, free or paid—as long as both consolidated Total Funding and Annual Revenue of you and your Affiliates do not exceed **USD 1,000,000**.
2. **Commercial License Above Thresholds**: If consolidated Total Funding or Annual Revenue of you and your Affiliates exceeds **USD 1,000,000**, you must obtain a separate written commercial license from **Shandong Maigang Data System Co., Ltd. (山东麦港数据系统有限公司)** before commencing or continuing any use of WHartTest or its Derivative Works.
3. **Attribution Requirement**: If you use WHartTest or its Derivative Works to provide products or services to third parties without a separate commercial license, you must prominently display `"Powered by WHartTest"` linked to `https://github.com/MGdaasLab/WHartTest`; absent a user interface, display the statement and link in publicly accessible documentation, an about page, API documentation, deliverables, or the service agreement.

When redistributing WHartTest or its Derivative Works, you must include these additional terms together with Apache License 2.0; third-party components separately identified as being under other licenses remain governed by those licenses. See [`LICENSE`](./LICENSE) for the full text, and [apache.org/licenses/LICENSE-2.0](https://www.apache.org/licenses/LICENSE-2.0) for Apache License 2.0.

For commercial licensing or partnership inquiries, please contact **Shandong Maigang Data System Co., Ltd. (山东麦港数据系统有限公司)** via the official repository channels.

<sub>All third-party product names, logos, and trademarks mentioned in this repository are the property of their respective owners and are used solely for identification and interoperability reference.</sub>

---

## Star History

<div align="center">

<a href="https://star-history.com/#MGdaasLab/WHartTest&Date">
  <img src="https://api.star-history.com/svg?repos=MGdaasLab/WHartTest&type=Date" alt="Star History Chart" width="840" />
</a>

</div>
