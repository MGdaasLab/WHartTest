/**
 * 节点环境初始化对话框：展示缺失组件 → 勾选包库中匹配的安装包 → 发起 env.init；
 * 持 node.package.manage 者可在此上传 / 删除安装包。平台只派「组件 + 包」，
 * 安装逻辑全部在节点侧（docs/AGENT-EXECUTION-ARCHITECTURE.md §5.5）。
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { AppDialog } from "../../host/AppDialog";
import { AppIcon } from "../../components/icon/AppIcon";
import { AppTable, textSorter } from "../../components";
import { Button, Checkbox, Input, Select, Tag, Upload } from "antd";
import type { TableProps } from "antd";
import { CircleCheck, CircleX } from "lucide-react";
import type { Language } from "../../host/ThemeProvider";
import { describeNodeError, nodesApi } from "./Nodes.api";
import { envComponentLabel, nodesCopy } from "./Nodes.copy";
import type { NodesCopy } from "./Nodes.copy";
import type {
  ExecutionNode,
  NodeEnvInitResult,
  NodeEnvPackage,
  NodeEnvReport,
} from "./Nodes.types";

interface NodeEnvDialogProps {
  open: boolean;
  node: ExecutionNode | null;
  canPackageManage: boolean;
  language: Language;
  onClose: () => void;
  /** 初始化完成把新快照交回列表就地更新（免整页重拉）。 */
  onEnvReport: (nodeId: string, report: NodeEnvReport) => void;
}

/** 平台匹配：goos（runtime.GOOS）优先；旧节点回落推导为单一平台，与服务端 env/init 同口径。 */
function packageOsCandidates(node: Pick<ExecutionNode, "goos" | "osName">): string[] {
  const goos = node.goos.trim().toLowerCase();
  if (goos === "windows" || goos === "linux" || goos === "darwin") return [goos];
  return [node.osName === "nt" ? "windows" : "linux"];
}

/** 组件展示名（快照不带 kind；未知名字回退原值；空名占位 —，兜住合成错误行）。 */
function componentDisplayName(name: string, envCopy: NodesCopy["env"]): string {
  if (!name) return "—";
  return envComponentLabel({ name, status: "missing" }, envCopy);
}

const COMPONENT_OPTIONS = [
  { value: "nodejs", label: "nodejs" },
  { value: "playwright", label: "playwright" },
  { value: "browser", label: "browser" },
];
const OS_OPTIONS = [
  { value: "windows", label: "windows" },
  { value: "linux", label: "linux" },
  { value: "darwin", label: "darwin" },
];
const ARCH_OPTIONS = [
  { value: "amd64", label: "amd64" },
  { value: "arm64", label: "arm64" },
  { value: "loong64", label: "loong64" },
];

/** 节点 → 进行中批次：关闭对话框再打开可续上轮询（模块级，随页面会话存活）。 */
const lastBatchByNode = new Map<string, { batchId: string; startedAt: number }>();

export function NodeEnvDialog({
  open,
  node,
  canPackageManage,
  language,
  onClose,
  onEnvReport,
}: NodeEnvDialogProps) {
  const copy = nodesCopy(language);
  const [packages, setPackages] = useState<NodeEnvPackage[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [initRunning, setInitRunning] = useState(false);
  const [results, setResults] = useState<NodeEnvInitResult[] | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadFields, setUploadFields] = useState({
    component: "nodejs",
    os: "linux",
    arch: "amd64",
    version: "",
    note: "",
  });
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const componentFieldId = useId();
  const osFieldId = useId();
  const archFieldId = useId();
  const versionFieldId = useId();
  const noteFieldId = useId();

  const loadPackages = useCallback(async () => {
    try {
      const items = await nodesApi.listPackages();
      setPackages(items);
      setLoadError(null);
    } catch (err) {
      setLoadError(describeNodeError(err, language));
    }
  }, [language]);

  useEffect(() => {
    if (!open) return;
    setResults(null);
    setSelected([]);
    setLoadError(null);
    void loadPackages();
    // 续上未完成批次（关过对话框 / 换过会话内导航）：有在跑批次就恢复轮询。
    if (node && !initRunning) {
      const last = lastBatchByNode.get(node.nodeId);
      if (last && Date.now() - last.startedAt < 35 * 60 * 1000) {
        void (async () => {
          try {
            const status = await nodesApi.getEnvInitStatus(node.nodeId, last.batchId);
            if (status.status === "done") {
              setResults(status.results ?? []);
              if (status.envReport) onEnvReport(node.nodeId, status.envReport);
              lastBatchByNode.delete(node.nodeId);
              return;
            }
            lastBatchByNode.set(node.nodeId, last);
            await pollBatchRef.current?.(node.nodeId, last.batchId);
          } catch {
            /* 批次查询失败按无批次处理 */
          }
        })();
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 仅在打开时续批次
  }, [open, node?.nodeId]);

  /** 缺失组件（保留 kind：browser 带「· Chrome」后缀，与环境异常列同口径）。 */
  const missing = useMemo(
    () => node?.envReport?.components.filter((c) => c.status === "missing") ?? [],
    [node],
  );

  const matching = useMemo(() => {
    if (!node || !packages) return [];
    const osList = packageOsCandidates(node);
    return packages.filter((p) => osList.includes(p.os) && p.arch === node.arch);
  }, [node, packages]);

  // 每个缺失组件默认勾选其最新一个包（按登记时间倒序取首个），人可以改。
  useEffect(() => {
    if (!open || packages === null) return;
    const defaults: string[] = [];
    for (const comp of missing) {
      const candidates = matching.filter((p) => p.component === comp.name);
      if (candidates.length > 0) {
        const sorted = [...candidates].sort((a, b) => (a.createdAt < b.createdAt ? 1 : -1));
        defaults.push(sorted[0].id);
      }
    }
    setSelected(defaults);
  }, [open, packages, missing, matching]);

  const pollBatchRef = useRef<((nodeId: string, batchId: string) => Promise<void>) | null>(null);

  const runInit = async () => {
    if (!node || selected.length === 0 || initRunning) return;
    setInitRunning(true);
    try {
      const batch = await nodesApi.initEnvironment(node.nodeId, selected);
      lastBatchByNode.set(node.nodeId, { batchId: batch.batchId, startedAt: Date.now() });
      await pollBatch(node.nodeId, batch.batchId);
    } catch (err) {
      setResults([{ component: "", ok: false, message: describeNodeError(err, language) }]);
      setInitRunning(false);
    }
  };

  /** 轮询批次到 done；瞬时请求失败容错继续（服务端批次仍在跑，误报会诱导重复发起）。 */
  const pollBatch = async (nodeId: string, batchId: string) => {
    setInitRunning(true);
    try {
      const deadline = Date.now() + 35 * 60 * 1000;
      let consecutiveErrors = 0;
      for (;;) {
        if (Date.now() > deadline) {
          setResults([{ component: "", ok: false, message: init.initTimeout }]);
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 2500));
        try {
          const status = await nodesApi.getEnvInitStatus(nodeId, batchId);
          consecutiveErrors = 0;
          if (status.status === "done") {
            setResults(status.results ?? []);
            if (status.envReport) onEnvReport(nodeId, status.envReport);
            return;
          }
        } catch {
          consecutiveErrors += 1;
          if (consecutiveErrors >= 10) {
            setResults([{ component: "", ok: false, message: init.pollBroken }]);
            return;
          }
        }
      }
    } finally {
      setInitRunning(false);
    }
  };

  pollBatchRef.current = pollBatch;

  const runUpload = async () => {
    if (!uploadFile || uploading) return;
    setUploading(true);
    try {
      await nodesApi.uploadPackage(uploadFile, uploadFields);
      setUploadFile(null);
      setUploadFields((prev) => ({ ...prev, version: "", note: "" }));
      await loadPackages();
    } catch (err) {
      setLoadError(describeNodeError(err, language));
    } finally {
      setUploading(false);
    }
  };

  const runDelete = async (id: string) => {
    if (busyId !== null) return;
    setBusyId(id);
    try {
      await nodesApi.deletePackage(id);
      setPackages((prev) => prev?.filter((p) => p.id !== id) ?? null);
    } catch (err) {
      setLoadError(describeNodeError(err, language));
    } finally {
      setBusyId(null);
    }
  };

  if (!node && !canPackageManage) return null;
  const manageOnly = !node;
  const init = copy.envInit;

  /** 包库表格：组件 / 版本 / 平台 / 文件（大小 + 备注）/ 操作。 */
  const packageColumns: NonNullable<TableProps<NodeEnvPackage>["columns"]> = [
    {
      title: init.componentLabel,
      key: "component",
      sorter: textSorter<NodeEnvPackage>((pkg) =>
        componentDisplayName(pkg.component, copy.env),
      ),
      render: (_, pkg) => (
        <Tag className="nodes-envinit-pkg-tag">
          {componentDisplayName(pkg.component, copy.env)}
        </Tag>
      ),
    },
    {
      title: init.versionLabel,
      key: "version",
      sorter: textSorter<NodeEnvPackage>((pkg) => pkg.version),
      render: (_, pkg) => pkg.version,
    },
    {
      title: init.platformCol,
      key: "platform",
      sorter: textSorter<NodeEnvPackage>((pkg) => `${pkg.os} / ${pkg.arch}`),
      render: (_, pkg) => `${pkg.os} / ${pkg.arch}`,
    },
    {
      title: init.fileLabel,
      key: "filename",
      sorter: textSorter<NodeEnvPackage>((pkg) => pkg.filename),
      render: (_, pkg) => (
        <>
          <span className="nodes-envinit-file-cell" title={pkg.filename}>
            {pkg.filename}
          </span>
          <span className="nodes-envinit-file-note">
            {Math.max(1, Math.ceil(pkg.sizeBytes / 1024 / 1024))} MB
            {pkg.note ? ` · ${pkg.note}` : ""}
          </span>
        </>
      ),
    },
    {
      title: copy.cols.actions,
      key: "ops",
      align: "center" as const,
      render: (_, pkg) => (
        <Button
          htmlType="button"
          variant="text"
          color="danger"
          className="nodes-danger"
          aria-label={init.deleteAria(pkg.filename)}
          disabled={busyId === pkg.id}
          onClick={() => void runDelete(pkg.id)}
        >
          {init.deleteBtn}
        </Button>
      ),
    },
  ];

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={manageOnly ? init.manageBtn : init.dialogTitle(node.name)}
      size="lg"
      footer={
        !manageOnly && missing.length > 0 && matching.length > 0 ? (
          <Button
            htmlType="button"
            type="primary"
            disabled={selected.length === 0 || initRunning}
            onClick={() => void runInit()}
          >
            {initRunning ? init.initRunningBtn : init.initRun}
          </Button>
        ) : null
      }
    >
      <div className="nodes-envinit">
        {!manageOnly ? (
          <section>
            <div className="nodes-envinit-title">{init.missingTitle}</div>
            {missing.length === 0 ? (
              <div className="nodes-envinit-quiet">{init.noMissing}</div>
            ) : (
              <div className="nodes-envinit-missing">
                {missing.map((comp) => (
                  <Tag key={comp.name} color="warning">
                    {copy.env.missingLabel(envComponentLabel(comp, copy.env))}
                  </Tag>
                ))}
              </div>
            )}
          </section>
        ) : null}

        {!manageOnly && missing.length > 0 ? (
          <section>
            <div className="nodes-envinit-title">{init.pickTitle}</div>
            {matching.length === 0 ? (
              <div className="nodes-envinit-quiet">{init.noPackages}</div>
            ) : (
              <div className="nodes-envinit-pkgs">
                {matching.map((p) => {
                  const checked = selected.includes(p.id);
                  return (
                    <label
                      key={p.id}
                      className={`nodes-envinit-pkg-row${checked ? " is-checked" : ""}`}
                    >
                      <Checkbox
                        checked={checked}
                        onChange={(event) =>
                          setSelected((prev) => {
                            if (event.target.checked) {
                              // 服务端单次编排至多 8 个包：勾满即拒绝再勾，免得提交必 400（WHTEST-1672）。
                              if (prev.length >= 8) return prev;
                              return [...prev, p.id];
                            }
                            return prev.filter((id) => id !== p.id);
                          })
                        }
                      />
                      <span className="nodes-envinit-pkg-body">
                        <span className="nodes-envinit-pkg-meta">
                          <Tag className="nodes-envinit-pkg-tag">
                            {componentDisplayName(p.component, copy.env)}
                          </Tag>
                          <span className="nodes-envinit-pkg-ver">{p.version}</span>
                          <span className="nodes-envinit-pkg-size">
                            {Math.max(1, Math.ceil(p.sizeBytes / 1024 / 1024))} MB
                          </span>
                        </span>
                        <span className="nodes-envinit-pkg-file" title={p.filename}>
                          {p.filename}
                        </span>
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
            {initRunning ? <div className="nodes-envinit-hint">{init.initRunning}</div> : null}
          </section>
        ) : null}

        {!manageOnly && results !== null ? (
          <section>
            <div className="nodes-envinit-title">{init.resultsTitle}</div>
            <div className="nodes-envinit-results">
              {results.map((r, index) => (
                <div
                  key={r.artifactId ?? `r-${index}`}
                  className={`nodes-envinit-result ${r.ok ? "is-ok" : "is-fail"}`}
                >
                  <AppIcon icon={r.ok ? CircleCheck : CircleX} size={16} />
                  <span className="nodes-envinit-result-text">
                    {r.component ? (
                      <span className="nodes-envinit-result-comp">
                        {componentDisplayName(r.component, copy.env)}
                        {r.ok && r.version ? (
                          <span className="nodes-envinit-result-ver">{r.version}</span>
                        ) : null}
                      </span>
                    ) : null}
                    {r.message ? (
                      <span className="nodes-envinit-result-msg">{r.message}</span>
                    ) : null}
                  </span>
                </div>
              ))}
            </div>
          </section>
        ) : null}

        {canPackageManage ? (
          <section className="nodes-envinit-library">
            <div className="nodes-envinit-title">{init.uploadTitle}</div>
            <div className="nodes-envinit-form">
              <div className="nodes-envinit-field">
                <label className="nodes-envinit-label" htmlFor={componentFieldId}>
                  {init.componentLabel}
                </label>
                <Select
                  id={componentFieldId}
                  aria-label={init.componentLabel}
                  value={uploadFields.component}
                  options={COMPONENT_OPTIONS}
                  onChange={(value) =>
                    setUploadFields((prev) => ({ ...prev, component: value }))
                  }
                />
              </div>
              <div className="nodes-envinit-field">
                <label className="nodes-envinit-label" htmlFor={osFieldId}>
                  {init.osLabel}
                </label>
                <Select
                  id={osFieldId}
                  aria-label={init.osLabel}
                  value={uploadFields.os}
                  options={OS_OPTIONS}
                  onChange={(value) => setUploadFields((prev) => ({ ...prev, os: value }))}
                />
              </div>
              <div className="nodes-envinit-field">
                <label className="nodes-envinit-label" htmlFor={archFieldId}>
                  {init.archLabel}
                </label>
                <Select
                  id={archFieldId}
                  aria-label={init.archLabel}
                  value={uploadFields.arch}
                  options={ARCH_OPTIONS}
                  onChange={(value) => setUploadFields((prev) => ({ ...prev, arch: value }))}
                />
              </div>
              <div className="nodes-envinit-form-halves">
                <div className="nodes-envinit-field">
                  <label className="nodes-envinit-label" htmlFor={versionFieldId}>
                    {init.versionLabel}
                  </label>
                  <Input
                    id={versionFieldId}
                    value={uploadFields.version}
                    placeholder={init.versionLabel}
                    onChange={(event) =>
                      setUploadFields((prev) => ({ ...prev, version: event.target.value }))
                    }
                  />
                </div>
                <div className="nodes-envinit-field">
                  <label className="nodes-envinit-label" htmlFor={noteFieldId}>
                    {init.noteLabel}
                  </label>
                  <Input
                    id={noteFieldId}
                    value={uploadFields.note}
                    placeholder={init.noteLabel}
                    onChange={(event) =>
                      setUploadFields((prev) => ({ ...prev, note: event.target.value }))
                    }
                  />
                </div>
              </div>
              <div className="nodes-envinit-field nodes-envinit-form-file">
                <span className="nodes-envinit-label">{init.fileLabel}</span>
                <div className="nodes-envinit-file-row">
                  <Upload
                    aria-label={init.fileLabel}
                    maxCount={1}
                    beforeUpload={(file) => {
                      // 不真正上传：留本地 File 交给 nodesApi.uploadPackage（WHTEST-1676：走 antd 组件）。
                      setUploadFile(file);
                      return false;
                    }}
                    onRemove={() => setUploadFile(null)}
                  >
                    <Button htmlType="button">{init.filePickBtn}</Button>
                  </Upload>
                  <Button
                    htmlType="button"
                    type="primary"
                    disabled={!uploadFile || !uploadFields.version || uploading}
                    onClick={() => void runUpload()}
                  >
                    {uploading ? init.uploading : init.uploadBtn}
                  </Button>
                </div>
              </div>
            </div>
            {packages !== null && packages.length > 0 ? (
              <AppTable<NodeEnvPackage>
                className="nodes-envinit-table"
                rowKey="id"
                columns={packageColumns}
                dataSource={packages}
              />
            ) : (
              <div className="nodes-envinit-quiet">{init.libraryEmpty}</div>
            )}
          </section>
        ) : null}

        {loadError ? (
          <div className="callout callout--danger nodes-form-alert" role="alert">
            <span>{loadError}</span>
          </div>
        ) : null}
      </div>
    </AppDialog>
  );
}
