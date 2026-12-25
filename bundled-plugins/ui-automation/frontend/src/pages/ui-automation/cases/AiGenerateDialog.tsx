/*
 * AI 生成 UI 自动化用例弹窗（两个来源页签；t-1122 转交对话执行）：
 * - 「自由描述目标」恒在；「从「测试用例」导入」是跨插件互操作来源
 *   （host.plugin.listAvailable 探测提供方、host.plugin.call 一次自动拉全，
 *   提供方未安装 / 停用时页签不渲染，manual 段照常）。
 * - 弹窗只保留配置项（来源页签 / 执行节点 / 环境 / 目标说明 / 参考清单），它们是转交参数的
 *   来源；「转交 AI 对话生成」按钮自己不发起长等待，而是按需求插件同款 handoff 机制把参数
 *   转交快捷对话抽屉：服务端原子占位（casegen_job）→ openChat 自动发送 → 对话里的
 *   wharttest__ui_browser_open / step / save_case 真实操作并落库；过程与结果在对话里可见、
 *   可交互、可追问，切走 iframe 不丢结果。
 * - 互操作导入条目（test-cases）无法作为本插件工具的 caseIds 解析，其内容以
 *   「参考摘要」随 goal 转交（aiHandoff.buildReferenceDigest：cases.get@1 取全量后压缩，
 *   失败回落清单条目摘要；单条 600 / 总 3600 字符封顶），对话工具把 goal 原样传给生成链路。
 * - 范围钥匙与对话工具同构（uiCasegenRunKey）：manual / 互操作来源按「数据段里那份 goal 文本」
 *   哈希（与工具收到的 goal 逐字一致，含 sanitize 限长——超长 / 多行目标不再出现页面与工具
 *   两把钥匙，J1dwnddMDnqCCsBJ）。
 * - 参考条目无勾选上限（t-1316）：勾选条目按模型并发分批转交（每批一个 casegen_job
 *   占位 + 一次对话自动发送），其余批次按模型并发排队执行；清单头部实时显示已选条数。
 * - 落库归档：每批把本批的参考条目作为数据段 sources（编号 + 标题 | caseId）下发给对话，
 *   模型保存用例时回传 sourceCaseId，服务端按该测试用例的目录结构在 UI 自动化的目录树里
 *   逐级复制目录并把用例归到末级（用例页左侧树是插件自己的目录树，不镜像测试用例侧）。
 * - 参考清单按 documentId → module 两级树形分组展示（ImportCaseTree，t-1285 抽出共用，
 *   对齐 test-cases 用例页的文档树交互）：组行折叠箭头 + 组内计数 + 组级勾选
 *   （antd 级联与半选态），「未关联文档」「未分配」兜底组固定垫底；拉取先走
 *   「未关联需求」专项请求（requirementUnlinked，WHTEST-2398）再翻主通道，一次自动
 *   拉全（无 300 条上限，也没有手动刷新 / 加载更多按钮）；勾选收集仍是 caseId 集合，
 *   顶部「全选」即全量条目，转交载荷 / runKey 不变。
 * - 组名按「需求目录 → 快照 → id」兜底展示（reqCatalog 传入 CasesTab 已拉好的目录）：
 *   关联需求快照缺文档 / 模块名（旧数据只存了 id）时不再把 doc-xxx 形式的 id 当组名显示。
 * - 「执行节点」显式可选（在线可选、离线禁用），默认值走 decideProbeNodeId 推荐，改选即
 *   nodes.remember 记忆；「环境」与壳层下拉同源（默认壳层当前值、改选经 env.selectEnv 持久化）。
 * - 跨页并发防护：先查存活占位给可读提示，再用原子 acquire 收口竞态；openChat 失败即撤占位。
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { Alert, App as AntdApp, Button, Checkbox, Form, Input, Segmented, Select, Typography } from 'antd';
import { FileText, Sparkles, Trash2, Upload } from 'lucide-react';
import {
  deletePageRun,
  deletePluginFile,
  errorMessage,
  getBridge,
  getVersionId,
  isCurrentScope,
  openChat,
  pageRuns,
  savePageRun,
  uploadPluginFile,
} from '../../../api';
import { AppDialog, AppForm, AppFormItem, AppIcon, AppUpload } from '../../../components';
import { optionLabel } from '../../../environment';
import type { InteropItem } from '../../../types';
import { useUiApp } from '../../../app/context';
import {
  DEFAULT_AI_CONCURRENCY,
  EXPORT_CASES_GET,
  TC_PLUGIN_ID,
  batchBySourceVersion,
  decideProbeNodeId,
  importTreeNameMaps,
  loadInteropItems,
  probeInterop,
  type InteropAvail,
  type RequirementCatalogEntry,
} from './shared';
import { ImportCaseTree } from './ImportCaseTree';
import { newHandoffRef } from '../chatHandoff';
import {
  buildPrompt,
  buildReferenceDigest,
  createGate,
  sanitizeValue,
  uiCasegenRunKey,
  type HandoffSection,
  type ReferenceDigestItem,
} from './aiHandoff';
import { casesSliceCopy } from './i18n';
import './cases.css';

/** 生成来源：自由描述 / 跨插件导入（测试用例）。 */
export type AiSource = 'manual' | 'cases';

export interface AiGenerateDialogProps {
  onClose: () => void;
  /** 转交成功后回调：带出全部批次 casegen_job 的 runKey 列表，供列表页轮询完成并自动刷新。 */
  onApplied: (handedRunKeys: string[]) => void;
  /** 模型并发（t-1316）：每批参考条目数，来自 cases/list 响应的 aiConcurrency（缺省 8）。 */
  aiConcurrency?: number;
  /**
   * 深链预选（「生成UI自动化」闭环）：test-cases 勾选用例经 host.navigate 带参跳来时由
   * CasesTab 传入。非空时弹窗直接落在「从「测试用例」导入」页签并拉取清单，清单落定后
   * 勾选这些 id（清单一次拉全，全量条目均可命中；对端 200 字符参数上限，超集会在来源页被拦下）。
   */
  preselectCaseIds?: string[];
  /**
   * 需求目录（CasesTab 已拉好的 requirements.list@1 结构，t-1297）：导入清单的关联需求
   * 快照只在保存时带过坐标才有文档 / 模块名称，旧快照只有 id——缺名称时按目录的当前
   * 名称兜底展示（buildImportTree 的 names 映射），目录不可用时回退 id（原行为）。
   */
  reqCatalog?: RequirementCatalogEntry[];
}

const PAGE_RUN_KIND = 'casegen_job';

interface AiGenerateFormValues {
  nodeId: string;
  envId: string;
  headless: boolean;
  goal: string;
}

export function AiGenerateDialog({ onClose, onApplied, aiConcurrency, preselectCaseIds, reqCatalog }: AiGenerateDialogProps) {
  const app = useUiApp();
  const { lang } = app.host;
  const copy = app.host.t;
  const sliceCopy = casesSliceCopy[lang];
  const { message } = AntdApp.useApp();

  const [mode, setMode] = useState<AiSource>(preselectCaseIds?.length ? 'cases' : 'manual');
  const [avail, setAvail] = useState<InteropAvail | null>(null);
  // 目录名映射：快照缺文档 / 模块名时按需求目录的当前名称兜底（目录随 CasesTab 拉取，晚到即重渲染升级）。
  const importNames = useMemo(() => importTreeNameMaps(reqCatalog ?? []), [reqCatalog]);
  const [srcItems, setSrcItems] = useState<InteropItem[]>([]);
  const [srcTotal, setSrcTotal] = useState(0);
  const [srcLoading, setSrcLoading] = useState(false);
  const [srcError, setSrcError] = useState('');
  const [selectedSrc, setSelectedSrc] = useState<Set<string>>(() => new Set());
  const [aiForm] = Form.useForm<AiGenerateFormValues>();
  const [handing, setHanding] = useState(false);
  // 分批转交进度（t-1316）：已发起 / 总批数（批次顺序发起，其余按模型并发排队）。
  const [batchProgress, setBatchProgress] = useState<{ done: number; total: number } | null>(null);
  const [runError, setRunError] = useState('');
  // 可选测试文件：页面流程含文件上传时作为 upload 步骤的文件来源（经 host.files.upload 持久化）。
  const [attachedFiles, setAttachedFiles] = useState<Array<{ id: string; filename: string; size: number }>>([]);
  const [uploadingCount, setUploadingCount] = useState(0);

  const uploadAttachedFile = async (file: File | null | undefined) => {
    if (!file) return;
    if (file.size > 8 * 1024 * 1024) {
      message.error(copy.stepUploadTooLarge);
      return;
    }
    setUploadingCount((count) => count + 1);
    try {
      const info = await uploadPluginFile(file, 'ui-automation');
      setAttachedFiles((prev) => {
        if (prev.some((item) => item.id === info.id)) return prev;
        return [...prev, { id: info.id, filename: info.filename || file.name || 'file', size: info.size }];
      });
    } catch (err) {
      const detail = errorMessage(err, lang);
      message.error(copy.stepUploadFailed + (detail ? `：${detail}` : ''));
    } finally {
      setUploadingCount((count) => Math.max(0, count - 1));
    }
  };

  const removeAttachedFile = (fileId: string) => {
    setAttachedFiles((prev) => prev.filter((item) => item.id !== fileId));
    void deletePluginFile(fileId).catch(() => undefined);
  };

  const listSeq = useRef(0);
  // 防重入闸门（splitHandoff 同款）：连点 / 弹窗重开只转交一次。
  const gateRef = useRef<ReturnType<typeof createGate> | null>(null);
  if (gateRef.current === null) gateRef.current = createGate();

  const nodesLoaded = app.nodes.loaded;
  const nodesItems = app.nodes.items;
  const nodesSelectedId = app.nodes.selectedId;
  const nodesIsOnline = app.nodes.isOnline;
  const nodeId = Form.useWatch('nodeId', aiForm);
  const headless = Form.useWatch('headless', aiForm);

  // 打开弹窗即刷新一次节点列表，并探测跨插件导入来源（探测不到提供方的页签不渲染，manual 段恒在）。
  useEffect(() => {
    void app.nodes.reload();
    let alive = true;
    void probeInterop((pluginId, timeoutMs) => getBridge().listAvailable(pluginId, timeoutMs))
      .then((next) => { if (alive) setAvail(next); });
    return () => { alive = false; };
    // 仅在打开时执行一次（组件由壳按需挂载）。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 深链预选：带参打开时直接落 cases 页签并拉取清单；清单拉全落定后应用预选（apply 一次）。
  const preselectRef = useRef<string[]>(preselectCaseIds ?? []);
  const preselectAppliedRef = useRef(false);
  useEffect(() => {
    if (!preselectRef.current.length) return;
    void fetchSrc('cases');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  useEffect(() => {
    // 拉全过程中 srcItems 逐页增长：等加载结束（srcLoading=false）再应用，预选 id 不因页序漏选。
    if (preselectAppliedRef.current || srcLoading || !srcItems.length || !preselectRef.current.length) return;
    preselectAppliedRef.current = true;
    const loaded = new Set(srcItems.map((item) => item.id));
    setSelectedSrc(new Set(preselectRef.current.filter((id) => loaded.has(id))));
  }, [srcItems, srcLoading]);

  // 默认选中值沿用 decideProbeNodeId 的推荐（唯一在线 / prefs 记忆在线节点 / 首个在线）；
  // 当前选择仍在线时保持（含用户改选），失效时回落到推荐值（与发起执行弹窗同口径）。
  useEffect(() => {
    if (!nodesLoaded) return;
    const current = aiForm.getFieldValue('nodeId');
    const next = current && nodesIsOnline(current) ? current : decideProbeNodeId(app.nodes);
    if (current !== next) aiForm.setFieldsValue({ nodeId: next });
    // app.nodes 由上述四个字段派生，收敛依赖避免逐渲染重跑。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nodesLoaded, nodesItems, nodesSelectedId, nodesIsOnline]);

  const onlineCount = app.nodes.online().length;
  // 选项文案与发起执行弹窗同口径：名称 · 在线状态 · 系统/架构（在线可选、离线禁用）。
  const nodeOptions = nodesItems.map((node) => ({
    value: node.nodeId,
    label: app.nodes.optionLabel(node),
    disabled: String(node.status) !== 'online',
  }));
  const nodeHint = (() => {
    if (app.nodes.error) return copy.nodeLoadFailed(errorMessage(app.nodes.error, lang));
    if (!nodesItems.length) return copy.nodeNoneHint;
    if (!onlineCount) return copy.nodeAllOfflineHint;
    return '';
  })();

  const envLoaded = app.env.loaded;
  const envItems = app.env.envs;
  const envCurrentId = app.env.currentId;
  const envSelectEnv = app.env.selectEnv;
  const envId = Form.useWatch('envId', aiForm);

  // 默认选中壳层当前环境（currentId 已按环境清单校验过归属）；用户改选后保持，
  // 所选环境被删除时回落壳层当前值（与壳层环境下拉同一数据源与语义）。
  useEffect(() => {
    const current = aiForm.getFieldValue('envId');
    const next = current && envItems.some((env) => env.id === current) ? current : envCurrentId;
    if (current !== next) aiForm.setFieldsValue({ envId: next });
  }, [envLoaded, envItems, envCurrentId]);

  // 无环境 / 读失败的可读引导：复用壳层同款文案（「项目配置 › 环境」）。
  const envHint = (() => {
    if (app.env.error && !envItems.length) {
      return copy.envLoadFailed(errorMessage(app.env.error, lang));
    }
    if (envLoaded && !envItems.length) return copy.envNoneHint;
    return '';
  })();
  const envOptions = envItems.map((env) => ({ value: env.id, label: optionLabel(env) }));
  const goal = Form.useWatch('goal', aiForm);

  /** 清空在途拉取与已选（切回 manual 页签时用）。 */
  const resetListState = () => {
    listSeq.current += 1;
    setSrcItems([]);
    setSelectedSrc(new Set());
    setSrcTotal(0);
    setSrcError('');
    setSrcLoading(false);
  };

  // 参考清单一次拉全：cases 走跨插件互操作（host.plugin.call，200→50→25→10 降档），
  // 自动翻页到穷尽；每页落定即刷新清单与头部计数（「已加载 X / N 条」实时推进）。
  const fetchSrc = async (source: AiSource) => {
    if (source === 'manual') return;
    const my = ++listSeq.current;
    setSrcItems([]);
    setSelectedSrc(new Set());
    setSrcError('');
    setSrcTotal(0);
    setSrcLoading(true);
    try {
      const result = await loadInteropItems({
        source,
        call: (pluginId, exportName, params) => getBridge().pluginCall(pluginId, exportName, params),
        onProgress: (items, total) => {
          if (my !== listSeq.current) return;
          setSrcItems(items);
          setSrcTotal(total);
        },
      });
      if (my !== listSeq.current) return;
      setSrcItems(result.items);
      setSrcTotal(result.total);
      setSrcError(result.error ? errorMessage(result.error, lang) : '');
    } catch (err) {
      if (my === listSeq.current) setSrcError(errorMessage(err, lang));
    } finally {
      if (my === listSeq.current) setSrcLoading(false);
    }
  };

  // 点页签切来源：清空已选与在途拉取并重渲染；manual 段没有导入清单。
  const switchMode = (next: AiSource) => {
    if (next === mode) return;
    setMode(next);
    setRunError('');
    if (next === 'manual') {
      resetListState();
      return;
    }
    void fetchSrc(next);
  };

  const allIds = srcItems.map((it) => it.id);
  const checkedCount = allIds.filter((id) => selectedSrc.has(id)).length;
  const allChecked = allIds.length > 0 && checkedCount === allIds.length;
  const someChecked = checkedCount > 0 && checkedCount < allIds.length;

  // 「全选」即全量条目（清单已一次拉全，不存在部分加载态）。
  const toggleAll = () => {
    setSelectedSrc((prev) => {
      const next = new Set(prev);
      for (const id of allIds) {
        if (allChecked) next.delete(id);
        else next.add(id);
      }
      return next;
    });
  };

  // 勾选 id ∩ 清单（拉全后即全量）；id → 条目查表用 Map，大清单（数千条）下避免逐条 some 的 O(n²)。
  const srcItemById = useMemo(() => new Map(srcItems.map((it) => [String(it.id), it])), [srcItems]);
  const chosenIds = [...selectedSrc].filter((id) => srcItemById.has(id));

  /**
   * 组装转交用的 goal 文本：manual 用用户原文；互操作来源在目标后拼接参考摘要
   * （test-cases 有 cases.get@1 时逐条取全量再压缩，失败回落清单条目摘要）。
   * 返回值经过 sanitizeValue 限长——它同时是占位钥匙的哈希输入，与对话工具收到的 goal 逐字一致。
   */
  const buildGoalText = async (ids: string[], formGoal: string): Promise<string> => {
    const goalText = formGoal.trim();
    if (mode === 'manual') return sanitizeValue(goalText, 4000);
    const digestItems: ReferenceDigestItem[] = [];
    for (const id of ids) {
      const item = srcItemById.get(id);
      if (!item) continue;
      if (avail?.caseGet) {
        try {
          const full = await getBridge().pluginCall(TC_PLUGIN_ID, EXPORT_CASES_GET, { id });
          const fullItem = (full as { item?: InteropItem } | null)?.item;
          if (fullItem) {
            digestItems.push(interopDigestItem(fullItem));
            continue;
          }
        } catch {
          /* fall back to the summary item */
        }
      }
      digestItems.push(interopDigestItem(item));
    }
    const digest = buildReferenceDigest(digestItems);
    return sanitizeValue(goalText ? `${goalText}；参考条目：${digest}` : `参考条目：${digest}`, 4000);
  };

  // 转交对话执行（t-1122）：原子占位 → openChat 自动发送 → handoffId 回写占位。
  const runGenerate = async (values: AiGenerateFormValues) => {
    const gate = gateRef.current;
    if (!gate || !gate.enter() || handing) return;
    setRunError('');
    const goalText = String(values.goal || '').trim();
    // 节点 / 环境由 Form 校验拦截；这里只收口 goal / caseIds 至少其一的跨来源业务约束。
    if (mode !== 'manual' && !chosenIds.length) {
      setRunError(sliceCopy.aiGenPickItems);
      gate.release();
      return;
    }
    const submitNodeId = String(values.nodeId || '').trim();
    const submitEnvId = String(values.envId || '').trim();
    setHanding(true);
    try {
      // 分批转交（t-1316）：勾选条目按模型并发（cases/list 的 aiConcurrency）切片，每批一个
      // casegen_job 占位 + 一次对话自动发送；批次顺序发起，服务端模型池按并发排队执行。
      // 全部版本范围可跨版本勾选（版本范围挑选口径）：批次先按源用例自身项目版本分组再切片，
      // 每批一个版本——落库版本跟随源用例（行内无版本回退生效版本）；manual 来源没有
      // 勾选条目：单批（占位钥匙与切批前同构，caseIds=[]，生效版本）。
      const batches = mode === 'manual'
        ? [{ versionId: getVersionId(), caseIds: [] as string[] }]
        : batchBySourceVersion(chosenIds, srcItems, aiConcurrency || DEFAULT_AI_CONCURRENCY, getVersionId());
      const handedRunKeys: string[] = [];
      setBatchProgress({ done: 0, total: batches.length });
      for (let batchIndex = 0; batchIndex < batches.length; batchIndex += 1) {
        const batch = batches[batchIndex];
        const batchIds = batch.caseIds;
        // 范围钥匙与对话工具同构：manual / 互操作按数据段那份 goal 文本哈希（先 sanitize——与工具
        // 收到的 goal 逐字一致，超长 / 多行不再两把钥匙）。摘要只带本批条目。
        const goalForHandoff = await buildGoalText(batchIds, values.goal);
        const runKey = uiCasegenRunKey(batch.versionId, goalForHandoff, batchIds);
        // 跨页并发防护（预检给可读提示；拉取失败不拦——工具侧还有一道原子 acquire 兜底）。
        try {
          const res = await pageRuns(PAGE_RUN_KIND);
          const live = res.runs.find((row) => row.kind === PAGE_RUN_KIND && row.runKey === runKey);
          if (live) {
            continue;
          }
        } catch {
          // 预检通道失败不拦转交：竞态由服务端原子 acquire 收口。
        }
        // 转交引用页面自生成、登记占位时就写进 progress.handoffId（与 chatHandoff.buildHandoff
        // 同口径）：会话 handoffRef 与占位行从出生起就是同一条链接，停止 / 出错时平台按引用
        // 收口必然找得到这一行，不再依赖 openChat 之后的最佳努力回写。
        const handoffRef = newHandoffRef();
        const saved = await savePageRun({
          kind: PAGE_RUN_KIND,
          runKey,
          progress: {
            goal: sanitizeValue(goalForHandoff, 160),
            caseCount: batchIds.length,
            handoffId: handoffRef,
            handoffPending: true,
          },
          acquire: true,
        }).catch(() => null);
        if (saved && saved.busy === true) {
          // 原子占位 busy：对方刚抢先占位（预检与写入之间的竞态窗口由此收口）。
          continue;
        }
        // 数据段：工具入参全部收进围栏（goal 放宽到 4000，宿主 handoff 限长 8000 之内）。
        const pairs: Array<[string, string]> = [
          ['tool', 'wharttest__ui_browser_open'],
          ['environmentId', submitEnvId],
          ['nodeId', submitNodeId],
          ['headless', values.headless ? 'true' : 'false'],
          ['runKey', runKey],
          ['language', lang],
        ];
        // 本批版本跟随源用例自身项目版本（版本范围挑选口径）；无版本的批回退生效版本。
        if (batch.versionId) pairs.push(['projectVersionId', batch.versionId]);
        // 目标说明（互操作来源含参考摘要）是 manual / interop 范围的生成输入与钥匙组成。
        if (goalForHandoff) pairs.push(['goal', goalForHandoff]);
        // 数据段的列表段：已上传的测试文件（id + 文件名）随每个批次下发，供 AI 在上传步骤里
        // 引用；「从测试用例导入」时再带本批的参考条目 sources（编号 + 标题 | caseId）——
        // 模型保存用例时按它回传 sourceCaseId，服务端据此把用例归到该测试用例的目录结构下。
        const dataSections: HandoffSection[] = [];
        if (attachedFiles.length) {
          dataSections.push({
            label: 'files',
            items: attachedFiles.map((item) => ({ name: item.filename, id: item.id })),
          });
        }
        if (batchIds.length) {
          dataSections.push({
            label: 'sources',
            items: batchIds.flatMap((id) => {
              const item = srcItemById.get(id);
              const name = [String(item?.code ?? ''), String(item?.title ?? item?.name ?? '')]
                .filter(Boolean)
                .join(' ');
              return item ? [{ name: name || id, id }] : [];
            }),
          });
        }
        const prompt = buildPrompt(
          'ui_casegen',
          pairs,
          dataSections,
          copy.aiGenHandoffPrompt,
          4000,
        );
        try {
          await openChat(prompt, true, {
            nodeId,
            title: copy.aiGenTitle,
            ref: handoffRef,
            tools: [
              'wharttest__ui_browser_open',
              'wharttest__ui_browser_step',
              'wharttest__ui_browser_save_case',
              'wharttest__ui_browser_close',
            ],
          });
        } catch (err) {
          // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底；本批撤占位，
          // 后续批次停止发起（已完成的批次照常排队执行）。
          setRunError(errorMessage(err, lang));
          void deletePageRun(PAGE_RUN_KIND, runKey).catch(() => null);
          break;
        }
        handedRunKeys.push(runKey);
        setBatchProgress({ done: batchIndex + 1, total: batches.length });
      }
      if (!handedRunKeys.length) {
        // 所有批次都被并发占位抢走：按 busy 提示收口。
        message.error(copy.aiGenHandoffBusy);
        setHanding(false);
        return;
      }
      message.success(copy.aiGenHandoffToast);
      onApplied(handedRunKeys);
      // 宿主已拉起对话抽屉，直接关闭弹窗，不再滞留二次确认态。
      onClose();
    } finally {
      gate.release();
    }
  };

  const sourceLabel = mode === 'cases' ? copy.aiGenSourceCases : '';
  const segButtons: Array<{ key: AiSource; label: string; visible: boolean }> = [
    { key: 'manual', label: copy.aiGenSourceManual, visible: true },
    { key: 'cases', label: copy.aiGenSourceCases, visible: Boolean(avail?.cases) },
  ];

  return (
    <AppDialog
      title={copy.aiGenTitle}
      open
      onClose={() => { if (!handing) onClose(); }}
      size="lg"
      closeOnBackdrop={false}
      footer={[
        <Button key="close" onClick={onClose}>{copy.close}</Button>,
        <Button
          key="run"
          type="primary"
          loading={handing}
          disabled={onlineCount === 0}
          onClick={() => aiForm.submit()}
        >
          <AppIcon icon={Sparkles} size={14} />
          <span>{copy.aiGenRun}</span>
        </Button>,
      ]}
    >
      <AppForm
        className="ua-cases-ai-body"
        form={aiForm}
        layout="vertical"
        initialValues={{ nodeId: '', envId: '', headless: true, goal: '' }}
        onFinish={(values) => void runGenerate(values)}
      >
        {batchProgress ? (
          <div className="ua-cases-muted" role="status">
            {sliceCopy.aiGenBatchProgress(batchProgress.done, batchProgress.total)}
          </div>
        ) : null}
        <Segmented<AiSource>
          aria-label={copy.aiGenTitle}
          value={mode}
          options={segButtons
            .filter((segment) => segment.visible)
            .map((segment) => ({ value: segment.key, label: segment.label }))}
          onChange={(value) => switchMode(value)}
        />
        {mode !== 'manual' ? (
          <section className="ua-cases-import" aria-label={sourceLabel}>
            <header className="ua-cases-import-head">
              <span className="ua-cases-import-title">{sourceLabel}</span>
              <Checkbox
                checked={allChecked}
                indeterminate={someChecked}
                disabled={!allIds.length}
                onChange={toggleAll}
              >{sliceCopy.selectAll}</Checkbox>
              <span className="ua-cases-loaded">{sliceCopy.loadedCount(srcItems.length, srcTotal)}</span>
              {checkedCount > 0 ? (
                <span className="ua-cases-selected">{sliceCopy.selectedCount(checkedCount)}</span>
              ) : null}
            </header>
            <div className="ua-cases-import-list">
              {/* 树形分组清单（t-1285 抽出共用 ImportCaseTree）：勾选语义与旧平铺清单一致。
               * 全部版本范围下叶子标注所属版本（版本范围挑选口径）：行自带展示名优先，回退宿主映射。 */}
              <ImportCaseTree
                items={srcItems}
                labels={{ noDocument: sliceCopy.noDocumentGroup, unassigned: sliceCopy.unassignedGroup }}
                names={importNames}
                selectedIds={[...selectedSrc]}
                onSelectedIdsChange={(ids) => setSelectedSrc(new Set(ids))}
                emptyText={srcError || (srcLoading ? sliceCopy.fetchingList : sliceCopy.interopEmpty)}
                versionLabel={(item) => (
                  isCurrentScope()
                    ? ''
                    : String(item.versionName ?? '')
                      || app.host.versionNames[String(item.versionId ?? '')]
                      || String(item.versionId ?? '')
                      || sliceCopy.noVersion
                )}
              />
            </div>
            {srcError && allIds.length ? (
              <Alert className="ua-cases-import-alert" type="warning" showIcon title={srcError} />
            ) : null}
          </section>
        ) : null}
        <AppFormItem
          name="nodeId"
          label={sliceCopy.aiGenNodeLabel}
          className="ua-cases-ai-node"
          required
          rules={[{ required: true, message: sliceCopy.aiGenNoNode }]}
        >
          <Select
            style={{ width: '100%' }}
            placeholder={nodesItems.length ? copy.nodeAllOffline : copy.nodeNone}
            disabled={!nodesItems.length || handing}
            options={nodeOptions}
            onChange={(value) => {
              // 与执行偏好同一存储：探页默认与发起执行弹窗共用，下次打开沿用该选择。
              app.nodes.remember(String(value || ''));
            }}
            aria-label={sliceCopy.aiGenNodeLabel}
          />
        </AppFormItem>
        {nodeHint ? (
          <Typography.Text type="warning" style={{ marginTop: -8, fontSize: 'var(--fs-xs)' }}>{nodeHint}</Typography.Text>
        ) : null}
        <AppFormItem
          name="envId"
          label={copy.envSelectCaption}
          className="ua-cases-ai-env"
          required
          rules={[{ required: true, message: envHint || copy.envNoDefault }]}
        >
          <Select
            style={{ width: '100%' }}
            placeholder={copy.envNoDefault}
            disabled={!envItems.length || handing}
            options={envOptions}
            onChange={(value) => {
              // 与壳层环境下拉同一偏好存储：改选即同步壳层，下次打开沿用该选择。
              envSelectEnv(String(value || ''));
            }}
            aria-label={copy.envSelectLabel}
          />
        </AppFormItem>
        {envHint ? (
          <Typography.Text type="warning" style={{ marginTop: -8, fontSize: 'var(--fs-xs)' }}>{envHint}</Typography.Text>
        ) : null}
        <AppFormItem name="headless" valuePropName="checked" style={{ marginBottom: 0 }}>
          <Checkbox disabled={handing}>{copy.runHeadlessLabel}</Checkbox>
        </AppFormItem>
        {!headless ? (
          // 有头模式在无图形环境的两种结局（验证直接失败 / 探页静默降级）：弹窗内显式提示。
          <Typography.Text type="warning" style={{ marginTop: -8, fontSize: 'var(--fs-xs)' }}>{copy.runHeadlessHint}</Typography.Text>
        ) : null}
        <AppFormItem
          name="goal"
          label={copy.aiGenGoalLabel}
          rules={[
            () => ({
              validator(_, value) {
                if (mode === 'manual' && !String(value || '').trim()) {
                  return Promise.reject(new Error(copy.aiGenGoalEmpty));
                }
                return Promise.resolve();
              },
            }),
          ]}
        >
          <Input.TextArea
            id="ua-cases-ai-goal"
            rows={3}
            placeholder={copy.aiGenGoalPh}
            disabled={handing}
          />
        </AppFormItem>
        <AppFormItem label={copy.aiGenFilesLabel}>
          <div className="ua-cases-ai-files">
            <div className="ua-cases-ai-files-head">
              <AppUpload<File>
                showUploadList={false}
                multiple
                disabled={handing}
                beforeUpload={(chosen) => {
                  void uploadAttachedFile(chosen);
                  return false;
                }}
              >
                <Button variant="text" color="default" disabled={handing} data-testid="ai-gen-file-upload">
                  <AppIcon icon={Upload} size={14} />
                  <span>{uploadingCount > 0 ? copy.stepUploading : copy.stepUploadChoose}</span>
                </Button>
              </AppUpload>
              <span className="ua-cases-ai-files-hint">{copy.aiGenFilesHint}</span>
            </div>
            {attachedFiles.length ? (
              <div className="ua-cases-ai-files-list">
                {attachedFiles.map((item) => (
                  <div key={item.id} className="ua-cases-ai-file">
                    <AppIcon icon={FileText} size={14} />
                    <span className="ua-cases-ai-file-name" title={item.filename}>{item.filename}</span>
                    <Button
                      variant="text"
                      color="default"
                      disabled={handing}
                      aria-label={`${copy.aiGenFilesRemove}: ${item.filename}`}
                      title={copy.aiGenFilesRemove}
                      onClick={() => removeAttachedFile(item.id)}
                    >
                      <AppIcon icon={Trash2} size={14} />
                    </Button>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        </AppFormItem>
        {runError ? <Alert className="ua-cases-status" type="error" showIcon title={runError} /> : null}
      </AppForm>
    </AppDialog>
  );
}

/** 互操作条目 → 参考摘要输入：有全量字段的（cases.get@1）带前置条件与步骤名压缩。 */
function interopDigestItem(item: InteropItem): ReferenceDigestItem {
  const title = String(item.name ?? item.title ?? item.code ?? item.id ?? '');
  const steps = Array.isArray(item.steps) ? item.steps : [];
  const stepNames = steps
    .map((step) => (step && typeof step === 'object' ? String((step as { name?: unknown }).name ?? '').trim() : ''))
    .filter(Boolean)
    .map((name, i) => `${i + 1}.${name}`)
    .join(' ');
  const pre = String(item.preconditions ?? '').trim();
  // 关联需求标签随参考摘要转交，给模型交代用例的归属背景（t-1278）；无关联 / 快照缺坐标时
  // 不出现在摘要里。落库归档走数据段 sources + sourceCaseId（见 runGenerate），不靠这段文字。
  const refs = Array.isArray(item.requirements)
    ? (item.requirements as Array<Record<string, unknown>>).filter(
        (ref) => ref && typeof ref === 'object' && String(ref.id ?? '').trim(),
      )
    : [];
  const first = refs[0];
  const reqLabel = first
    ? `关联需求：${String(first.code ?? '') ? `${String(first.code)} ` : ''}${String(first.title ?? '')}` + (refs.length > 1 ? ` 等 ${refs.length} 条` : '')
    : '';
  const detailParts = [
    pre ? `前置：${pre}` : '',
    stepNames ? `步骤：${stepNames}` : '',
    !pre && !stepNames && item.description ? String(item.description) : '',
    reqLabel,
  ].filter(Boolean);
  return { code: String(item.code ?? ''), title, detail: detailParts.join('；') };
}
