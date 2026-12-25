/*
 * 新建 / 编辑测试套件弹窗（对齐旧 ui/suites.js openEditor / saveEditor 与
 * uiAutomationSuitePicker.test.ts 钉住的统一列表交互）：
 * - 名称*、描述、失败即停复选框（suites/create|update 的 stopOnFail）；
 * - 用例池（cases/list page 1 pageSize 200）+ 单一统一列表：全部用例按编号排序展示在
 *   限高 420px 的滚动容器里，顶部搜索框纯前端过滤（编号 / 名称）；
 * - 打开时另拉一次需求目录（requirements.list@1 弱依赖）：树分组的快照缺文档 / 模块名时
 *   按目录当前名称兜底（ImportCaseTree names），失败回退 id 展示；
 * - 勾选 = 追加到已选末尾（勾选顺序即执行顺序），取消勾选 = 移除并自动前移后续顺序号；
 *   编辑已有套件时既有 caseIds 先勾上并显示顺序号；
 * - 已选行内上移 / 下移（在已选数组内交换，展示上跨过未勾选行）/ 删除按钮；
 *   操作按钮放 label 外（HTML 不允许 label 内嵌 button）；
 * - 重渲染（勾选 / 换序 / 搜索）不重置滚动位置；
 * - 保存把已选顺序原样作为 caseIds 提交，成功后回调 onSaved（父级关弹窗 + 刷新）。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Checkbox, Form, Input, Tooltip } from 'antd';
import { ArrowDown, ArrowUp, Trash2 } from 'lucide-react';
import { errorMessage, getBridge, getVersionId, isCurrentScope, read, write } from '../../../api';
import { useUiApp } from '../../../app/context';
import { AppDialog, AppForm, AppFormItem, AppIcon } from '../../../components';
import type { CaseListResponse, Suite, UiCase } from '../../../types';
import { ImportCaseTree } from '../cases/ImportCaseTree';
import { importTreeNameMaps, loadRequirementCatalog, type InteropCaller, type RequirementCatalogEntry } from '../cases/shared';
import { suitesCopy } from './i18n';
import {
  CASE_POOL_PAGE_SIZE,
  filterPickCases,
  movePickedCase,
  removePickedCase,
  sortCasesByCode,
} from './shared';
import './suites.css';

interface SuiteFormValues {
  name: string;
  description: string;
  stopOnFail: boolean;
}

interface SuiteEditorModalProps {
  suite: Suite | null;
  onClose: () => void;
  onSaved: () => void;
}

export function SuiteEditorModal({ suite, onClose, onSaved }: SuiteEditorModalProps) {
  const app = useUiApp();
  const host = app.host;
  const copy = host.t;
  const slice = suitesCopy(host.lang);
  const { message } = AntdApp.useApp();

  const [suiteForm] = Form.useForm<SuiteFormValues>();
  const [selected, setSelected] = useState<string[]>(() => [...((suite && suite.caseIds) || [])]);
  const [pool, setPool] = useState<UiCase[]>([]);
  const [pickKw, setPickKw] = useState('');
  const [saving, setSaving] = useState(false);
  // 需求目录（t-1297 同款）：用例上的关联需求快照缺文档 / 模块名时按目录的当前名称兜底展示
  // （requirements.list@1 弱依赖，失败按「无目录」降级——组名回退 id，与 AI 生成导入同一口径）。
  const [reqCatalog, setReqCatalog] = useState<RequirementCatalogEntry[]>([]);

  // 弹窗按需挂载：打开即拉一次用例池（失败留空，对齐旧 openEditor 的 catch 空池）。
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const res = await read<CaseListResponse>('cases/list', { page: 1, pageSize: CASE_POOL_PAGE_SIZE });
        if (cancelled) return;
        setPool(Array.isArray(res?.items) ? res.items : []);
      } catch {
        if (!cancelled) setPool([]);
      }
    })();
    return () => { cancelled = true; };
  }, []);

  // 目录拉取（打开才取一次，不随用例池重试）：分页降档同 CasesTab；桥不可用 / 提供方缺失静默降级。
  useEffect(() => {
    let cancelled = false;
    const callCatalog: InteropCaller = (pluginId, exportName, params, timeoutMs) =>
      getBridge().pluginCall(pluginId, exportName, params, timeoutMs);
    void loadRequirementCatalog(callCatalog, isCurrentScope() ? getVersionId() : undefined)
      .then((catalog) => { if (!cancelled) setReqCatalog(catalog); })
      .catch(() => undefined);
    return () => { cancelled = true; };
  }, []);
  const importNames = useMemo(() => importTreeNameMaps(reqCatalog), [reqCatalog]);

  const poolRef = useRef<HTMLDivElement | null>(null);
  const scrollTopRef = useRef(0);
  const rememberScroll = useCallback(() => {
    scrollTopRef.current = poolRef.current ? poolRef.current.scrollTop : 0;
  }, []);
  // 重渲染（勾选 / 换序 / 删除 / 搜索）后恢复用户的滚动位置（旧 renderSuiteCaseList 同口径）。
  useLayoutEffect(() => {
    const el = poolRef.current;
    if (el && el.scrollTop !== scrollTopRef.current) el.scrollTop = scrollTopRef.current;
  });

  // 树形浏览清单（t-1285）：按编号排序 + 搜索词前端过滤；映射成树组件的条目形态。
  const treeItems = useMemo(
    () => filterPickCases(sortCasesByCode(pool), pickKw).map((c) => ({ ...c })),
    [pool, pickKw],
  );
  const poolById = useMemo(() => new Map(pool.map((c) => [c.id, c])), [pool]);

  const onSave = async (values: SuiteFormValues) => {
    setSaving(true);
    try {
      const payload = {
        name: values.name.trim(),
        description: values.description.trim(),
        stopOnFail: values.stopOnFail,
        caseIds: selected,
      };
      if (suite) await write('suites/update', { id: suite.id, ...payload });
      else await write('suites/create', payload);
      message.success(copy.saved);
      onSaved();
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    } finally {
      setSaving(false);
    }
  };

  const title = suite ? `${copy.suiteEditTitle} · ${suite.code}` : copy.suiteCreateTitle;

  return (
    <AppDialog
      open
      title={title}
      size="md"
      closeOnBackdrop={false}
      onClose={onClose}
      footer={[
        <Button key="cancel" disabled={saving} onClick={onClose}>{copy.cancel}</Button>,
        <Button key="save" type="primary" loading={saving} onClick={() => suiteForm.submit()}>
          {copy.save}
        </Button>,
      ]}
    >
      <AppForm
        className="ua-suite-form"
        style={{ display: 'flex', flexDirection: 'column', gap: 12 }}
        form={suiteForm}
        layout="vertical"
        onFinish={(values) => void onSave(values)}
        initialValues={{
          name: suite?.name || '',
          description: suite?.description || '',
          stopOnFail: Boolean(suite?.stopOnFail),
        }}
      >
        <AppFormItem
          name="name"
          label={copy.fieldName}
          required
          rules={[{ required: true, whitespace: true, message: copy.suiteNameRequired }]}
        >
          <Input id="ua-suite-name" autoFocus />
        </AppFormItem>
        <AppFormItem name="description" label={copy.fieldDescription}>
          <Input.TextArea id="ua-suite-desc" rows={2} />
        </AppFormItem>
        <AppFormItem name="stopOnFail" valuePropName="checked" style={{ marginBottom: 0 }}>
          <Checkbox>{copy.suiteStopOnFailLabel}</Checkbox>
        </AppFormItem>
        <div className="ua-field">
          <div className="ua-field-label">{copy.suiteCasesHeading}</div>
          <Input
            type="search"
            value={pickKw}
            placeholder={copy.suiteSearchCases}
            aria-label={copy.suiteSearchCases}
            allowClear
            onChange={(event) => setPickKw(event.target.value)}
          />
          {/* 树形浏览与勾选（t-1285，与 AI 生成导入页签共用 ImportCaseTree）：
           * 重渲染不重置滚动：容器 DOM 稳定 + 每次渲染后恢复 scrollTop。 */}
          <div
            ref={poolRef}
            className="ua-suites-pool"
            role="group"
            aria-label={copy.suitePickLabel}
            onScroll={rememberScroll}
          >
            <ImportCaseTree
              items={treeItems}
              labels={{ noDocument: slice.noDocumentGroup, unassigned: slice.unassignedGroup }}
              names={importNames}
              selectedIds={selected}
              onSelectedIdsChange={setSelected}
              emptyText={copy.suitePickEmpty}
            />
          </div>
          {/* 已选顺序列表（勾选顺序即执行顺序）：顺序号 + 上移 / 下移 / 删除。 */}
          <div className="ua-suites-picked" data-testid="suite-picked">
            {selected.length ? selected.map((id, idx) => {
              const pickedCase = poolById.get(id);
              return (
                <div className="ua-suites-row" key={id}>
                  <span
                    className="ua-suites-no"
                    title={slice.orderBadge(idx + 1)}
                  >
                    {idx + 1}
                  </span>
                  <span className="ua-suites-code">{pickedCase?.code || '—'}</span>
                  <span className="ua-suites-name" title={pickedCase?.name}>{pickedCase?.name || id}</span>
                  <span className="ua-suites-acts">
                    <Tooltip title={copy.stepMoveUp}>
                      <Button
                        variant="text"
                        color="default"
                        aria-label={copy.stepMoveUp}
                        disabled={idx === 0}
                        onClick={() => setSelected((prev) => movePickedCase(prev, idx, 'up'))}
                      >
                        <AppIcon icon={ArrowUp} size={12} />
                      </Button>
                    </Tooltip>
                    <Tooltip title={copy.stepMoveDown}>
                      <Button
                        variant="text"
                        color="default"
                        aria-label={copy.stepMoveDown}
                        disabled={idx === selected.length - 1}
                        onClick={() => setSelected((prev) => movePickedCase(prev, idx, 'down'))}
                      >
                        <AppIcon icon={ArrowDown} size={12} />
                      </Button>
                    </Tooltip>
                    <Tooltip title={copy.delete}>
                      <Button
                        variant="text"
                        color="default"
                        danger
                        aria-label={copy.delete}
                        onClick={() => setSelected((prev) => removePickedCase(prev, idx))}
                      >
                        <AppIcon icon={Trash2} size={12} />
                      </Button>
                    </Tooltip>
                  </span>
                </div>
              );
            }) : (
              <div className="ua-suites-pool-empty">{slice.pickedEmpty}</div>
            )}
          </div>
        </div>
      </AppForm>
    </AppDialog>
  );
}
