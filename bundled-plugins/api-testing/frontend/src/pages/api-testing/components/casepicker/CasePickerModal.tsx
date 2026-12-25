/**
 * Shared test-case picker, ported from the vanilla `ui/casepicker.js` (+ `casegroups.js`):
 * lists cases of the test-cases plugin (`cases.list@1`, an optional consumer), grouped
 * by requirement document → module. Every review status is listed unless `approvedOnly` asks
 * for approved cases only (scenario linking); `exclude` marks linked cases disabled with an
 * "already linked" tag when given (AI generation lets the model inspect and update an existing
 * scenario instead). Browsing keeps document groups collapsed, searching expands them;
 * multi-select renders group-all checkboxes, single-select (scenario linking) does not. Confirm
 * hands back immutable case snapshots (`PickedCase[]`).
 *
 * 一次拉全（与 ui-automation 导入清单同一口径，WHTEST-2398 类问题的统一收口）：先跑
 * 「未关联需求」专项通道（`requirementUnlinked: true`）再翻主通道，两条通道按 id 去重、
 * 逐页增量上屏，预算阶梯（200→50→25→10，提供方拒绝大页时降级重试同一页）翻到穷尽——
 * 不再有静默条数上限与「加载更多」，未关联用例不再随编号顺序沉底饿死。
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Button, Checkbox, Spin } from 'antd';
import { ChevronRight, RefreshCcw } from 'lucide-react';
import { useHost } from '../../../../hooks/useHost';
import { usePluginModalMask } from '../../../../hooks/usePluginModalMask';
import { getCopy, type Copy } from '../../../../i18n';
import {
  casesExportsAvailable,
  computeScope,
  loadRequirementNameMaps,
  pluginCasesCall,
  resolveError,
  resolveRequirementCoords,
  type RequirementNameMaps,
} from '../../../../api';
import { PRIORITIES, SEARCH_DEBOUNCE_MS } from '../../../../constants';
import { num } from '../../../../utils/format';
import { AppDialog } from '../../../../components/AppDialog';
import { AppSearch } from '../../../../components/search';
import { EmptyData } from '../../../../components/empty';
import { AppIcon } from '../../../../components/icon/AppIcon';
import { PriorityBadge } from '../../../../components/badges';
import {
  buildTree,
  groupOf,
  requirementIdsOf,
  strOf,
  type CoordMap,
  type DocGroup,
  type ModuleGroup,
  type RawCase,
  type ReqCoords,
} from './caseGroups';

const CASE_LIST = 'cases.list@1';
/**
 * 单次拉取的每页预算（条）：首页直接按提供方的单页上限（MAX_PAGE_SIZE=200）取，把
 * 「一次拉全」的往返次数压到 ceil(总量/200)；提供方拒绝大页（互操作网关 1 MiB 响应上限）
 * 时按 200 → 50 → 25 → 10 逐档降级重试同一页。与 ui-automation 的 IMPORT_PAGE_BUDGETS 同档。
 */
const PAGE_BUDGETS = [200, 50, 25, 10];
/** 防御性翻页上限（页）：诚实提供方到不了（短页 / 总量 / 零新增都会先停），只兜异常源持续给新数据的情形。 */
const PICKER_MAX_PAGES = 1000;

/** Immutable snapshot returned by the picker confirm; feeds scenario/test linking and AI jobs. */
export interface PickedCase {
  id: string;
  code: string;
  title: string;
  module: string;
  priority: string;
  status: string;
}

type StringValueKeys<T> = { [K in keyof T]: T[K] extends string ? K : never }[keyof T];

export interface CasePickerModalProps {
  open: boolean;
  onClose: () => void;
  onConfirm: (picked: PickedCase[]) => void;
  /** true = 文档组 / 模块组标题带整组勾选框（场景关联的单选不显示组勾选框）。 */
  multiple?: boolean;
  /** 已关联到测试项 / 场景的用例 id：行内禁用并标注「已关联」。 */
  exclude?: string[];
  /** 只列出已通过评审的测试用例（场景关联单选用；AI 生成默认列全部评审状态）。 */
  approvedOnly?: boolean;
  /** 弹窗标题（缺省用「选择测试用例」）。 */
  title?: string;
  /** 标题下的说明文案的文案键（缺省 aiCasePickHint）。 */
  hintKey?: StringValueKeys<Copy>;
}

function isCaseRow(value: unknown): value is RawCase {
  return Boolean(value) && typeof value === 'object' && strOf((value as RawCase).id) !== '';
}

function summarize(item: RawCase, labels: Copy['caseStatusLabels']): PickedCase {
  const status = strOf(item.status);
  const priority = strOf(item.priority);
  return {
    id: strOf(item.id),
    code: strOf(item.code),
    title: strOf(item.title),
    module: strOf(item.module),
    priority: (PRIORITIES as readonly string[]).includes(priority) ? priority : 'P1',
    status: Object.prototype.hasOwnProperty.call(labels, status) ? status : 'draft',
  };
}

function normalizeCoords(value: unknown): ReqCoords | null {
  if (!value || typeof value !== 'object') return null;
  const rec = value as Record<string, unknown>;
  return {
    documentId: strOf(rec.documentId),
    documentName: strOf(rec.documentName),
    moduleId: strOf(rec.moduleId),
    moduleName: strOf(rec.moduleName),
  };
}

export function CasePickerModal({
  open,
  onClose,
  onConfirm,
  multiple = true,
  exclude,
  approvedOnly = false,
  title,
  hintKey = 'aiCasePickHint',
}: CasePickerModalProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  usePluginModalMask(open);

  const [keywordInput, setKeywordInput] = useState('');
  const [keyword, setKeyword] = useState('');
  const [items, setItems] = useState<RawCase[]>([]);
  const [total, setTotal] = useState(0);
  const [picked, setPicked] = useState<ReadonlySet<string>>(new Set<string>());
  const [docOpen, setDocOpen] = useState<Record<string, boolean>>({});
  const [modOpen, setModOpen] = useState<Record<string, boolean>>({});
  const [coords, setCoords] = useState<CoordMap>({});
  // 需求目录名映射（api.ts loadRequirementNameMaps，页会话缓存）：快照只有 id 的分组按需求
  // 目录的当前文档 / 模块名展示，晚到即重渲染升级；弱依赖，失败保持快照 / id 兜底。
  const [nameMaps, setNameMaps] = useState<RequirementNameMaps | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [probed, setProbed] = useState(false);
  const [providerReady, setProviderReady] = useState(false);

  const seqRef = useRef(0);
  const listRef = useRef<HTMLDivElement | null>(null);
  const itemsRef = useRef(items);
  const keywordRef = useRef(keyword);
  const coordsRef = useRef(coords);
  /** 在途的坐标解析 id：逐页 commit 反复触发解析时挡住重复请求（kit 的并发去重有微任务窗口）。 */
  const coordsInflightRef = useRef<Set<string>>(new Set());
  const nameMapsRef = useRef<RequirementNameMaps | null>(null);
  const openRef = useRef(open);
  const debounceRef = useRef<number | null>(null);
  itemsRef.current = items;
  keywordRef.current = keyword;
  coordsRef.current = coords;
  openRef.current = open;

  const excludeKey = useMemo(
    () => (exclude || []).map((id) => String(id || '')).filter(Boolean).join(','),
    [exclude],
  );
  const excludeSet = useMemo(
    () => new Set(excludeKey ? excludeKey.split(',') : []),
    [excludeKey],
  );

  const resolveCoords = (rows: RawCase[], seq: number) => {
    const ids: string[] = [];
    for (const row of rows) ids.push(...requirementIdsOf(row));
    // 逐页 commit 会带着同一批 id 反复进来：已解析的靠 coordsRef 挡掉，在途的靠
    // coordsInflightRef 挡掉（kit 的并发去重有微任务竞态窗口），不重复发请求。
    const pending = [...new Set(ids)].filter(
      (id) => !(id in coordsRef.current) && !coordsInflightRef.current.has(id),
    );
    if (!pending.length) return;
    for (const id of pending) coordsInflightRef.current.add(id);
    void resolveRequirementCoords(pending).then((res) => {
      const merged: CoordMap = { ...coordsRef.current };
      for (const id of pending) {
        coordsInflightRef.current.delete(id);
        if (id in merged) continue;
        merged[id] = normalizeCoords(res[id]);
      }
      coordsRef.current = merged;
      if (seq !== seqRef.current || !openRef.current) return;
      setCoords(merged);
    });
  };

  /**
   * 一次拉全（WHTEST-2398 口径统一）：先「未关联需求」专项通道再翻主通道，按 id 去重、
   * 每页落定即增量上屏；翻页终止与 ui-automation 的导入清单同口径（短页 / 达到提供方总量 /
   * 整页零新增 / 防御性页数上限）。专项通道先执行是因为用例按编号升序分页、未关联用例编号
   * 靠后，只看主通道窗口时它们沉底饿死；它独立翻页 / 降档、不写 total（total 是全量口径），
   * 失败只停自己、主通道照常（错误随整次加载在页脚 / 空态上报）。旧提供方不认识该参数时
   * 会整份返回，由按 id 去重兜住，不产生重复条目。重入以 seq 收口：搜索重置后旧加载的
   * 后续页全部作废。
   */
  const load = async (): Promise<void> => {
    const seq = ++seqRef.current;
    setLoading(true);
    setError(null);
    const collected: RawCase[] = [];
    const seen = new Set<string>();
    let total: number | null = null;
    let error: unknown = null;
    // 版本范围只认宿主（版本范围挑选口径）：「当前版本」过滤到所选版本，「全部版本」列全部
    // 版本的用例（行内标版本名）——不再强制钉到生效版本；两条通道同一次口径。
    const scope: Record<string, unknown> = {};
    if (computeScope() === 'current' && host.versionId) scope.projectVersionId = host.versionId;
    /** 拉回一页并按 id 去重累计；返回「本页新增条数」（整页零新增说明提供方在原地打转）。 */
    const merge = (rawItems: unknown[]): number => {
      let fresh = 0;
      for (const entry of rawItems) {
        if (!isCaseRow(entry)) continue;
        const id = strOf(entry.id);
        if (!id || seen.has(id)) continue;
        seen.add(id);
        collected.push(entry);
        fresh += 1;
      }
      return fresh;
    };
    const commit = (): void => {
      setItems([...collected]);
      if (total !== null) setTotal(total);
      resolveCoords(collected, seq);
    };
    /** 每页预算档拉回一页：拒绝大页沿阶梯降级重试同一页，最低档仍失败才把错误交回（null）。 */
    const fetchPage = async (
      pageNo: number,
      budgetIdx: number,
      extra: Record<string, unknown>,
    ): Promise<{ res: unknown; pageSize: number; budgetIdx: number } | null> => {
      let idx = budgetIdx;
      while (idx < PAGE_BUDGETS.length) {
        const pageSize = PAGE_BUDGETS[idx];
        try {
          const res = await pluginCasesCall(CASE_LIST, {
            page: pageNo,
            pageSize,
            keyword: keywordRef.current,
            // 场景关联仍只列已通过评审的用例；AI 生成按需放开评审状态筛选。
            ...(approvedOnly ? { statuses: ['approved'] } : {}),
            ...scope,
            ...extra,
          });
          return { res, pageSize, budgetIdx: idx };
        } catch (err) {
          if (idx < PAGE_BUDGETS.length - 1) {
            idx += 1;
            continue;
          }
          error = err;
          return null;
        }
      }
      return null;
    };
    try {
      // 通道一：「未关联需求」专项（requirementUnlinked，WHTEST-2398）——翻完即止，不写 total。
      let unlinkedPages = 0;
      let unlinkedIdx = 0;
      while (unlinkedPages < PICKER_MAX_PAGES) {
        const fetched = await fetchPage(unlinkedPages + 1, unlinkedIdx, { requirementUnlinked: true });
        if (seq !== seqRef.current) return;
        if (!fetched) break;
        const rawItems = Array.isArray((fetched.res as { items?: unknown } | null)?.items)
          ? ((fetched.res as { items?: unknown }).items as unknown[])
          : [];
        const fresh = merge(rawItems);
        unlinkedPages += 1;
        unlinkedIdx = fetched.budgetIdx;
        commit();
        if (rawItems.length < fetched.pageSize || fresh === 0) break;
      }
      // 通道二：主通道全量清单（含已关联需求的用例），total 用提供方的全量口径。
      let pages = 0;
      let idx = 0;
      while (pages < PICKER_MAX_PAGES) {
        const fetched = await fetchPage(pages + 1, idx, {});
        if (seq !== seqRef.current) return;
        if (!fetched) break;
        const raw = fetched.res as { items?: unknown; total?: unknown } | null;
        const rawItems = Array.isArray(raw?.items) ? (raw?.items as unknown[]) : [];
        const fresh = merge(rawItems);
        pages += 1;
        idx = fetched.budgetIdx;
        const rawTotal = Number(raw?.total);
        if (Number.isFinite(rawTotal) && rawTotal >= 0) total = rawTotal;
        else if (total === null) total = collected.length;
        commit();
        if (rawItems.length < fetched.pageSize) break;
        if (total !== null && collected.length >= total) break;
        if (fresh === 0) break;
      }
      if (seq !== seqRef.current) return;
      setTotal(total ?? collected.length);
      setError(error);
    } finally {
      if (seq === seqRef.current) setLoading(false);
    }
  };
  const loadRef = useRef(load);
  useEffect(() => {
    loadRef.current = load;
  });

  // 打开即重置并探测提供方；关闭（含卸载）作废在途请求与防抖。
  // ref 镜像要在这里一并清掉：本 effect 里发起的首次加载读的是 ref，而不是还没提交的 state。
  useEffect(() => {
    if (!open) return undefined;
    seqRef.current += 1;
    keywordRef.current = '';
    itemsRef.current = [];
    coordsRef.current = {};
    coordsInflightRef.current = new Set();
    nameMapsRef.current = null;
    setKeywordInput('');
    setKeyword('');
    setItems([]);
    setTotal(0);
    setPicked(new Set());
    setDocOpen({});
    setModOpen({});
    setCoords({});
    setNameMaps(null);
    setLoading(false);
    setError(null);
    setProbed(false);
    setProviderReady(false);
    void casesExportsAvailable()
      .then((ex) => {
        if (!openRef.current) return;
        setProviderReady(ex.list);
        setProbed(true);
      })
      .catch(() => {
        if (!openRef.current) return;
        setProviderReady(false);
        setProbed(true);
      });
    void loadRef.current();
    // 需求目录名懒加载（弱依赖）：页会话缓存、打开即拉，落定后升级只有 id 的分组名；
    // 探测不到提供方 / 失败都保持空映射（快照 / id 兜底），不报错。
    void loadRequirementNameMaps().then((maps) => {
      if (!openRef.current) return;
      if (!maps.documentNames.size && !maps.moduleNames.size) return;
      nameMapsRef.current = maps;
      setNameMaps(maps);
    });
    return () => {
      seqRef.current += 1;
      if (debounceRef.current !== null) {
        window.clearTimeout(debounceRef.current);
        debounceRef.current = null;
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const onSearchInput = (value: string) => {
    setKeywordInput(value);
    if (debounceRef.current !== null) window.clearTimeout(debounceRef.current);
    debounceRef.current = window.setTimeout(() => {
      debounceRef.current = null;
      if (!openRef.current) return;
      const next = value.trim();
      if (next !== keywordRef.current) {
        setDocOpen({});
        setModOpen({});
      }
      keywordRef.current = next;
      setKeyword(next);
      void loadRef.current();
    }, SEARCH_DEBOUNCE_MS);
  };

  const modGroupKey = (docKey: string, modKey: string) => JSON.stringify([docKey, modKey]);
  const browseMode = Boolean(keyword.trim());
  const isDocOpen = (key: string) => (key in docOpen ? docOpen[key] : browseMode);
  const isModOpen = (docKey: string, modKey: string) =>
    modGroupKey(docKey, modKey) in modOpen ? modOpen[modGroupKey(docKey, modKey)] : browseMode;

  const groupCheckState = (groupItems: RawCase[]) => {
    const selectable = groupItems.filter((item) => !excludeSet.has(strOf(item.id)));
    const on = selectable.filter((item) => picked.has(strOf(item.id))).length;
    return {
      disabled: selectable.length === 0,
      checked: selectable.length > 0 && on === selectable.length,
      indeterminate: on > 0 && on < selectable.length,
    };
  };

  const toggleGroup = (docKey: string, modKey: string | undefined, checked: boolean) => {
    const targets = itemsRef.current.filter((item) => {
      const g = groupOf(item, coordsRef.current, host.lang, nameMapsRef.current ?? undefined);
      return g.docKey === docKey && (modKey === undefined || g.modKey === modKey);
    });
    setPicked((prev) => {
      const next = new Set(prev);
      if (checked) {
        for (const item of targets) {
          const id = strOf(item.id);
          if (excludeSet.has(id)) continue;
          next.add(id);
        }
      } else {
        for (const item of targets) next.delete(strOf(item.id));
      }
      return next;
    });
  };

  const toggleRow = (item: RawCase, checked: boolean) => {
    const id = strOf(item.id);
    if (excludeSet.has(id)) return;
    if (!multiple && checked) {
      // 单选（场景关联）：新点中的那一行成为唯一选择。
      setPicked(new Set([id]));
      return;
    }
    setPicked((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  };

  const confirm = () => {
    if (!picked.size) return;
    const rows = itemsRef.current
      .filter((item) => picked.has(strOf(item.id)))
      .map((item) => summarize(item, t.caseStatusLabels));
    onClose();
    onConfirm(rows);
  };

  const tree = useMemo(
    () => buildTree(items, coords, host.lang, nameMaps ?? undefined),
    [items, coords, host.lang, nameMaps],
  );

  const renderRow = (item: RawCase) => {
    const id = strOf(item.id);
    const isPicked = picked.has(id);
    const disabled = excludeSet.has(id);
    const code = strOf(item.code);
    // 全部版本范围下每行标注所属版本（版本范围挑选口径）：行自带展示名优先，回退宿主版本映射。
    const versionTag =
      host.scopePref === 'all'
        ? strOf(item.versionName)
          || host.versionNames[strOf(item.versionId)]
          || strOf(item.versionId)
        : '';
    return (
      <div
        key={id}
        className={`at-pick-row at-link-row${isPicked ? ' is-picked' : ''}${disabled ? ' is-disabled' : ''}`}
        onClick={() => {
          if (!disabled) toggleRow(item, !isPicked);
        }}
      >
        <Checkbox
          aria-label={code || strOf(item.title) || id}
          disabled={disabled}
          checked={isPicked}
          onChange={(e) => toggleRow(item, e.target.checked)}
        />
        {/* 只展示用例名称；编码仅保留在 aria-label 里作无障碍标识。 */}
        <span className="at-pick-name at-ellipsis" title={strOf(item.title)}>
          {strOf(item.title)}
        </span>
        {versionTag ? (
          <span className="at-pick-version" title={versionTag}>
            {versionTag}
          </span>
        ) : null}
        <PriorityBadge priority={strOf(item.priority)} />
        {disabled ? <span className="at-tag">{t.alreadyLinked}</span> : null}
      </div>
    );
  };

  const groupCheckInput = (groupItems: RawCase[], onToggle: (checked: boolean) => void, name: string) => {
    const st = groupCheckState(groupItems);
    return (
      <span className="at-pick-group-check" title={t.pickGroupAll(name)}>
        <Checkbox
          aria-label={t.pickGroupAll(name)}
          disabled={st.disabled}
          checked={st.checked}
          indeterminate={st.indeterminate}
          onChange={(e) => onToggle(e.target.checked)}
        />
      </span>
    );
  };

  const renderModule = (doc: DocGroup, mod: ModuleGroup) => {
    const openState = isModOpen(doc.key, mod.key);
    return (
      <div
        key={mod.key}
        className={`at-pick-group at-pick-group--sub${openState ? '' : ' is-collapsed'}`}
        role="group"
        aria-label={mod.name}
      >
        <div className="at-pick-group-head">
          {multiple
            ? groupCheckInput(mod.items, (checked) => toggleGroup(doc.key, mod.key, checked), mod.name)
            : null}
          <Button
            variant="text"
            color="default"
            className="at-pick-group-toggle"
            aria-expanded={openState}
            title={openState ? t.collapseGroup : t.expandGroup}
            onClick={() =>
              setModOpen((prev) => ({ ...prev, [modGroupKey(doc.key, mod.key)]: !openState }))
            }
          >
            <AppIcon icon={ChevronRight} size={14} className="at-ic" />
            <span className="at-pick-group-name" title={mod.name}>
              {mod.name}
            </span>
            <span className="at-pick-group-count">{num(mod.items.length)}</span>
          </Button>
        </div>
        <div className="at-pick-group-body" hidden={!openState}>
          {mod.items.map((item) => renderRow(item))}
        </div>
      </div>
    );
  };

  const renderGroups = () => (
    <>
      {tree.map((doc) => {
        const openState = isDocOpen(doc.key);
        return (
          <div
            key={doc.key}
            className={`at-pick-group${openState ? '' : ' is-collapsed'}`}
            role="group"
            aria-label={doc.name}
          >
            <div className="at-pick-group-head">
              {multiple
                ? groupCheckInput(doc.items, (checked) => toggleGroup(doc.key, undefined, checked), doc.name)
                : null}
              <Button
                variant="text"
                color="default"
                className="at-pick-group-toggle"
                aria-expanded={openState}
                title={openState ? t.collapseGroup : t.expandGroup}
                onClick={() => setDocOpen((prev) => ({ ...prev, [doc.key]: !openState }))}
              >
                <AppIcon icon={ChevronRight} size={14} className="at-ic" />
                <span className="at-pick-group-name" title={doc.name}>
                  {doc.name}
                </span>
                <span className="at-pick-group-count">{num(doc.items.length)}</span>
              </Button>
            </div>
            <div className="at-pick-group-body" hidden={!openState}>
              {doc.modules.map((mod) => renderModule(doc, mod))}
            </div>
          </div>
        );
      })}
    </>
  );

  const listBody = () => {
    if (probed && !providerReady) {
      return <EmptyData variant="plain" module="default" title={t.casePickerUnavailable} description="" />;
    }
    if (error && !items.length) {
      return (
        <EmptyData variant="plain" module="default" title={t.loadFailed} description={resolveError(error)}>
          <Button
            icon={<AppIcon icon={RefreshCcw} size={14} />}
            onClick={() => void loadRef.current()}
          >
            {t.retry}
          </Button>
        </EmptyData>
      );
    }
    if (loading && !items.length) {
      return (
        <div className="at-inline-loading" role="status">
          <Spin />
          <span>{t.loading}</span>
        </div>
      );
    }
    if (!items.length) {
      return (
        <EmptyData
          variant="plain"
          module="default"
          title={t.aiCasePickEmpty}
          description={t.aiCasePickEmptyDesc}
        />
      );
    }
    return renderGroups();
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={title ?? t.aiCasePickTitle}
      size="lg"
      footer={
        <div className="at-dlg-foot">
          <span className="at-muted at-ellipsis" style={{ marginRight: 'auto' }}>
            {error && items.length ? resolveError(error) : ''}
          </span>
          <Button onClick={onClose}>{t.cancel}</Button>
          <Button
            type="primary"
            disabled={loading || picked.size === 0}
            onClick={confirm}
          >
            {t.aiCasePickConfirm(picked.size)}
          </Button>
        </div>
      }
    >
      <div className="at-picker-modal">
        <p className="at-dlg-text">{t[hintKey]}</p>
        <div className="at-link-bar">
          <AppSearch
            className="at-picker-search"
            block
            type="search"
            autoComplete="off"
            spellCheck={false}
            placeholder={t.aiCasePickSearch}
            aria-label={t.aiCasePickSearch}
            value={keywordInput}
            onChange={(e) => onSearchInput(e.target.value)}
          />
          <span className="at-count">{total ? t.totalRows(total) : ''}</span>
          {loading ? <Spin size="small" /> : null}
        </div>
        <div className="at-pick-list at-link-list at-pick-list--tall" ref={listRef} role="group">
          {listBody()}
        </div>
      </div>
    </AppDialog>
  );
}
