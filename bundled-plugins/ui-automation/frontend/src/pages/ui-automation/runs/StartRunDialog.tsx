import { useEffect, useState } from 'react';
import { App as AntdApp, Button, Checkbox, Form, Input, Select, Typography } from 'antd';
import { Play } from 'lucide-react';
import { errorMessage, read, write } from '../../../api';
import { AppDialog, AppForm, AppFormItem, AppIcon } from '../../../components';
import { optionLabel as envOptionLabel } from '../../../environment';
import { useUiApp } from '../../../app/context';
import type { StartRunDialogProps } from '../../../app/contracts';
import type { CaseListResponse, EnvironmentOption, Suite, SuiteListResponse, UiCase } from '../../../types';

type RunEngine = 'playwright' | 'whart-ui';

interface RunStartResponse {
  mode?: string;
  runId?: string;
  queued?: boolean;
  item?: { id?: string; code?: string };
}

interface NodeRunAck {
  ok?: boolean;
  queued?: boolean;
}

interface PickerData {
  cases: UiCase[];
  suites: Suite[];
}

interface StartRunFormValues {
  name: string;
  nodeId: string;
  envId: string;
  engine: RunEngine;
  headless: boolean;
}

function togglePicked(list: string[], id: string, on: boolean): string[] {
  return on ? [...list, id] : list.filter((item) => item !== id);
}

/**
 * 发起执行弹窗：无预选时并发拉 cases/list + suites/list（page 1 pageSize 100）做快速选择器，
 * 两侧都为空则提示并不打开；有预选（用例 / 套件入口）跳过选择器。两种引擎一律必选在线执行
 * 节点（无 nodeId 的执行请求一律不发）；runs/start 返回 mode=node 时紧接着触发 runs/node-run，
 * 触发失败自动 runs/cancel + runs/node-finalize 收尾；项目槽位被占时触发回执 queued=true，
 * 以排队提示收场（WHTEST-2404：记录保持排队，前一条结束后自动开始）。成功后由壳负责关弹窗、
 * 切页签并打开详情。
 */
export function StartRunDialog({ caseIds, suiteIds, onClose, onStarted }: StartRunDialogProps) {
  const app = useUiApp();
  const host = app.host;
  const copy = host.t;
  const { message } = AntdApp.useApp();

  const hasPreselect = caseIds.length > 0 || suiteIds.length > 0;

  const [ready, setReady] = useState(false);
  const [picker, setPicker] = useState<PickerData | null>(null);
  const [runForm] = Form.useForm<StartRunFormValues>();
  const [pickedCaseIds, setPickedCaseIds] = useState<string[]>([]);
  const [pickedSuiteIds, setPickedSuiteIds] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);

  // 打开即初始化：节点的在线状态随时会变，每次打开都重新拉一次，不拿上次的列表当现在。
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      await app.nodes.reload();
      if (cancelled) return;
      if (hasPreselect) {
        setReady(true);
        return;
      }
      try {
        const [cRes, sRes] = await Promise.all([
          read<CaseListResponse>('cases/list', { page: 1, pageSize: 100 }),
          read<SuiteListResponse>('suites/list', { page: 1, pageSize: 100 }),
        ]);
        if (cancelled) return;
        const cItems = Array.isArray(cRes?.items) ? cRes.items : [];
        const sItems = Array.isArray(sRes?.items) ? sRes.items : [];
        if (!cItems.length && !sItems.length) {
          message.info(copy.emptyCases);
          onClose();
          return;
        }
        setPicker({ cases: cItems, suites: sItems });
        setReady(true);
      } catch (err) {
        if (cancelled) return;
        message.error(errorMessage(err, host.lang));
        onClose();
      }
    })();
    return () => { cancelled = true; };
    // 仅在打开时初始化一次（组件由壳按需挂载）。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const nodesLoaded = app.nodes.loaded;
  const nodesItems = app.nodes.items;
  const nodesSelectedId = app.nodes.selectedId;
  const nodesIsOnline = app.nodes.isOnline;
  // 默认节点跟随壳的恢复值（当前选择失效时回落仍在线的记忆节点 / 首个在线节点）。
  useEffect(() => {
    if (!nodesLoaded) return;
    const current = runForm.getFieldValue('nodeId');
    runForm.setFieldsValue({ nodeId: current && nodesIsOnline(current) ? current : nodesSelectedId });
  }, [nodesLoaded, nodesItems, nodesSelectedId, nodesIsOnline]);

  const envCurrentId = app.env.currentId;
  // 环境在壳启动时已加载；对话框先开、环境后落定时补默认值。
  useEffect(() => {
    if (envCurrentId) {
      const current = runForm.getFieldValue('envId');
      if (!current) runForm.setFieldsValue({ envId: envCurrentId });
    }
  }, [envCurrentId]);

  const onlineCount = app.nodes.online().length;
  const nodeHint = (() => {
    if (app.nodes.error) return copy.nodeLoadFailed(errorMessage(app.nodes.error, host.lang));
    if (!nodesItems.length) return copy.nodeNoneHint;
    if (!onlineCount) return copy.nodeAllOfflineHint;
    return '';
  })();
  const envHint = (() => {
    if (!app.env.envs.length) return copy.envNoneHint;
    if (app.env.missing) return copy.envMissingHint(app.env.missing.name, app.env.missing.baseUrl);
    return '';
  })();
  const engineValue = Form.useWatch('engine', runForm);
  const headlessValue = Form.useWatch('headless', runForm);
  const engineHint = engineValue === 'whart-ui' ? copy.runEngineWhartUiHint : copy.runEnginePlaywrightHint;

  const onSubmit = async (values: StartRunFormValues) => {
    // 两种引擎都必选节点：Form 校验先行，这里再用空值兜底，不带 nodeId 的执行请求一律不发。
    const chosenNode = String(values.nodeId || '').trim();
    if (!chosenNode) return;
    const pickedCases = hasPreselect && caseIds.length ? caseIds : pickedCaseIds;
    const pickedSuites = hasPreselect && suiteIds.length ? suiteIds : pickedSuiteIds;
    if (!pickedCases.length && !pickedSuites.length) return;
    setSubmitting(true);
    try {
      const res = await write<RunStartResponse>("runs/start", {
        name: values.name.trim(),
        nodeId: chosenNode,
        environmentId: values.envId || undefined,
        headless: values.headless,
        engine: values.engine,
        caseIds: pickedCases,
        suiteIds: pickedSuites,
      });
      // 节点模式两步走：runs/start 只创建并返回 plan（runId 与计划一致）；紧接着触发宿主编排。
      // WHTEST-2404：项目槽位被占时 runs/start 返回 queued=true（记录已排队），触发钩子会
      // 回执 queued=true 不启动编排——同样照常触发，回执区分提示。
      if (res && res.mode === "node" && res.runId) {
        try {
          const ack = await write<NodeRunAck>("runs/node-run", {
            runId: res.runId,
            nodeId: chosenNode,
            nodeRun: { runId: res.runId },
          });
          if (ack && ack.queued) {
            // 排队不是失败：不补偿取消，列表里以「排队中」展示，前一条结束后自动开始。
            message.info(copy.runQueued);
            app.nodes.remember(chosenNode);
            onStarted(String(res.runId));
            return;
          }
        } catch (triggerErr) {
          // 触发失败 → 自动 runs/cancel + runs/node-finalize 落为「已取消」，不占住项目
          // 执行名额；收尾失败则保留记录，列表里仍可手动取消。
          try {
            await write("runs/cancel", { runId: res.runId });
            await write("runs/node-finalize", { runId: res.runId });
          } catch {
            /* 收尾失败则保留记录 */
          }
          message.error(copy.runTriggerFailed(errorMessage(triggerErr, host.lang)));
          onClose();
          return;
        }
      }
      app.nodes.remember(chosenNode);
      const item = res && res.item;
      if (item) message.success(copy.runStarted(String(item.code || item.id || "")));
      onStarted(String((item && item.id) || ""));
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    } finally {
      setSubmitting(false);
    }
  };

  const nodeOptions = nodesItems.map((node) => ({
    value: node.nodeId,
    label: app.nodes.optionLabel(node),
    disabled: String(node.status) !== "online",
  }));

  if (!ready) {
    return (
      <AppDialog open title={copy.runStartTitle} size="md" busy hideClose closeOnBackdrop={false} onClose={() => {}} footer={null}>
        <div role="status">{copy.loading}</div>
      </AppDialog>
    );
  }

  return (
    <AppDialog
      open
      title={copy.runStartTitle}
      size="md"
      closeOnBackdrop={false}
      onClose={onClose}
      footer={[
        <Button key="cancel" disabled={submitting} onClick={onClose}>{copy.cancel}</Button>,
        <Button
          key="run"
          type="primary"
          loading={submitting}
          disabled={onlineCount === 0}
          onClick={() => runForm.submit()}
        >
          <AppIcon icon={Play} size={14} />
          <span>{copy.run}</span>
        </Button>,
      ]}
    >
      <AppForm
        className="ua-run-form"
        style={{ display: 'flex', flexDirection: 'column', gap: 12 }}
        form={runForm}
        layout="vertical"
        initialValues={{ name: '', nodeId: '', envId: app.env.currentId, engine: 'playwright', headless: true }}
        onFinish={(values) => void onSubmit(values)}
      >
        <AppFormItem name="name" label={copy.runNameLabel}>
          <Input id="ua-run-name" />
        </AppFormItem>
        <AppFormItem
          name="nodeId"
          label={copy.runNodeLabel}
          required
          rules={[{ required: true, message: copy.runNodeRequired }]}
        >
          <Select
            style={{ width: '100%' }}
            placeholder={nodesItems.length ? copy.nodeAllOffline : copy.nodeNone}
            disabled={!nodesItems.length}
            options={nodeOptions}
            aria-label={copy.runNodeLabel}
          />
        </AppFormItem>
        {nodeHint ? (
          <Typography.Text type="warning" style={{ marginTop: -8, fontSize: 'var(--fs-xs)' }}>{nodeHint}</Typography.Text>
        ) : null}
        <AppFormItem name="envId" label={copy.runEnvLabel}>
          <Select
            style={{ width: '100%' }}
            placeholder={app.env.missing ? copy.envMissing : copy.envNoDefault}
            disabled={!app.env.envs.length}
            options={app.env.envs.map((option: EnvironmentOption) => ({ value: option.id, label: envOptionLabel(option) }))}
            aria-label={copy.runEnvLabel}
          />
        </AppFormItem>
        {envHint ? (
          <Typography.Text
            type={app.env.envs.length ? 'warning' : 'secondary'}
            style={{ marginTop: -8, fontSize: 'var(--fs-xs)' }}
          >
            {envHint}
          </Typography.Text>
        ) : null}
        <AppFormItem name="engine" label={copy.runEngineLabel}>
          <Select<RunEngine>
            style={{ width: '100%' }}
            options={[
              { value: 'playwright', label: copy.enginePlaywright },
              { value: 'whart-ui', label: copy.engineWhartUi },
            ]}
            aria-label={copy.runEngineLabel}
          />
        </AppFormItem>
        {/* 切引擎只换说明文案：两种引擎一律在所选执行节点上真跑。 */}
        <Typography.Text type="secondary" style={{ marginTop: -8, fontSize: 'var(--fs-xs)' }}>{engineHint}</Typography.Text>
        <AppFormItem name="headless" valuePropName="checked" style={{ marginBottom: 0 }}>
          <Checkbox>{copy.runHeadlessLabel}</Checkbox>
        </AppFormItem>
        {!headlessValue ? (
          // 有头模式在无图形环境会直接失败（对 AI 探页则是静默降级）：发起前显式提示口径（J1dwnddM29UoEmYx）。
          <Typography.Text type="warning" style={{ marginTop: -8, fontSize: 'var(--fs-xs)' }}>{copy.runHeadlessHint}</Typography.Text>
        ) : null}
        {!hasPreselect && picker ? (
          <div className="ua-field">
            <div className="ua-field-label">{copy.tabSuites} / {copy.tabCases}</div>
            <div style={{ maxHeight: 220, overflow: "auto", display: "flex", flexDirection: "column", gap: 2 }}>
              {picker.suites.map((suite) => (
                <Checkbox
                  key={suite.id}
                  checked={pickedSuiteIds.includes(suite.id)}
                  onChange={(e) => setPickedSuiteIds((list) => togglePicked(list, suite.id, e.target.checked))}
                >
                  <span>{suite.code}</span>
                  <span> {suite.name}</span>
                </Checkbox>
              ))}
              {picker.cases.map((item) => (
                <Checkbox
                  key={item.id}
                  checked={pickedCaseIds.includes(item.id)}
                  onChange={(e) => setPickedCaseIds((list) => togglePicked(list, item.id, e.target.checked))}
                >
                  <span>{item.code}</span>
                  <span> {item.name}</span>
                </Checkbox>
              ))}
            </div>
          </div>
        ) : null}
      </AppForm>
    </AppDialog>
  );
}