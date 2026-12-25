import { useEffect, useId, useState } from "react";
import { Button, Checkbox, Dropdown, Select, Tag, type MenuProps } from "antd";
import { AppIcon } from "../../../../components/icon";
import { Ellipsis, Power, Trash2 } from "lucide-react";
import { useTheme } from "../../../../host";
import {
  formatMaxOutputTokens,
  resolveDraftMaxOutputCeiling,
  type AiModelRecord,
  type ModelTestResult,
} from "./ModelConfigApi";
import { ModelConfigLevelPicker } from "./ModelConfigLevelPicker";
import { ModelConfigPlayIcon } from "./ModelConfigIcons";
import { MODEL_EDITOR_COPY } from "./ModelConfigEditorCopy";
import {
  DEFAULT_MODEL_MAX_ITERS,
  exceedsRecommendedMaxOutput,
  buildCatalogPatch,
  hasCatalogDifferences,
  MAX_MODEL_MAX_ITERS,
  MIN_MODEL_MAX_ITERS,
  summarizeCatalogRecommendation,
} from "./ModelConfigLimits";
import { useModelCatalogLookup } from "./ModelConfigUseProbes";
import { PROVIDER_COPY } from "./ProviderCopy";
import { canSetModelDefault } from "./ProviderPool";
import {
  modelRowDraft,
  modelRowDirty,
  validateModelRow,
  type ProviderModelDraft,
} from "./ProviderApi";
import type { AiProviderRecord } from "./ProviderApi";

export interface ProviderModelRowProps {
  model: AiModelRecord;
  provider: AiProviderRecord;
  /** 备用模型候选（同为对话 / 向量模型的整池记录）。 */
  allModels: AiModelRecord[];
  /** 操作级能力位：行内表单的编辑 / 保存与启停 = ai.model.edit，删除 = ai.model.delete，连通性测试 = ai.model.test。 */
  canEdit: boolean;
  canDelete: boolean;
  canTest: boolean;
  expanded: boolean;
  onToggleExpand: () => void;
  testing: boolean;
  /** 「测试工具调用」进行中的模型 id 命中本行时为 true（与连通性测试互斥）。 */
  toolsTesting: boolean;
  testResult?: ModelTestResult;
  saving: boolean;
  error: string | null;
  onSave: (draft: ProviderModelDraft) => void;
  onTest: (model: AiModelRecord) => void;
  onTestTools: (model: AiModelRecord) => void;
  onToggleEnabled: (model: AiModelRecord, enabled: boolean) => void;
  onDelete: (model: AiModelRecord) => void;
  /** 行头「设为默认」（ai.model.edit，WHTEST-1229）：这一行的请求进行中 + 回调。 */
  settingDefault: boolean;
  onSetDefault: (model: AiModelRecord) => void;
}

/**
 * 服务商下的模型行：默认只显示一行摘要，展开后是行内表单（不弹窗），保存才落库。
 * 默认指针不进表单：行头用实底「默认」标记醒目标出，其它已启用的行给一键「设为默认」。
 * 协议与密钥在服务商行上，这里不再出现 Base URL / API Key。
 * 没有编辑点的用户仍可展开查看参数（表单整体只读、没有保存），与只读用户看得到模块路由表同一口径。
 */
export function ProviderModelRow(props: ProviderModelRowProps) {
  const {
    model,
    provider,
    allModels,
    canEdit,
    canDelete,
    canTest,
    expanded,
    onToggleExpand,
  } = props;
  const {
    testing,
    toolsTesting,
    testResult,
    saving,
    error,
    onSave,
    onTest,
    onTestTools,
    onToggleEnabled,
    onDelete,
  } = props;
  const { settingDefault, onSetDefault } = props;
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  const uid = useId().replace(/:/g, "");
  const fieldId = (key: string) => "pvdr-row-" + uid + "-" + key;

  const [draft, setDraft] = useState<ProviderModelDraft>(() =>
    modelRowDraft(model),
  );
  const [localError, setLocalError] = useState<string | null>(null);
  const [invalidField, setInvalidField] = useState<string | null>(null);
  const [catalogApplied, setCatalogApplied] = useState(false);

  // models.dev 推荐规格（WHTEST-1015）：展开时按当前模型 ID + 服务商查目录；离线 / 未命中时静默。
  const catalog = useModelCatalogLookup(
    expanded,
    draft.modelId,
    provider.providerKey,
  );

  // 收起即丢弃未保存的改动：再次展开时总是回到服务端记录（页面上有「改动只在点保存后落库」的提示）。
  useEffect(() => {
    if (expanded) return;
    setDraft(modelRowDraft(model));
    setLocalError(null);
    setInvalidField(null);
    setCatalogApplied(false);
  }, [expanded, model]);

  // 默认指针只经行头「设为默认」即时落库、不在表单里改：服务端记录变了就让草稿跟上，
  // 否则展开中的旧草稿会在下一次「保存」里把 isDefault 写回旧值、悄悄撤掉刚设的默认。
  useEffect(() => {
    setDraft((prev) =>
      prev.isDefault === model.isDefault
        ? prev
        : { ...prev, isDefault: model.isDefault },
    );
  }, [model.isDefault]);

  const patch = (partial: Partial<ProviderModelDraft>) => {
    setDraft((prev) => ({ ...prev, ...partial }));
    if (localError) {
      setLocalError(null);
      setInvalidField(null);
    }
  };

  const appendLevel = (level: string) => {
    const next = draft.reasoningLevels.includes(level)
      ? draft.reasoningLevels.filter((item) => item !== level)
      : [...draft.reasoningLevels, level];
    patch({
      reasoningLevels: next,
      defaultReasoningLevel: next.includes(draft.defaultReasoningLevel)
        ? draft.defaultReasoningLevel
        : next[0] || "",
    });
  };

  const submit = () => {
    const failure = validateModelRow(draft, copy);
    if (failure) {
      setLocalError(failure.message);
      setInvalidField(failure.fieldId);
      return;
    }
    setLocalError(null);
    setInvalidField(null);
    onSave(draft);
  };

  const applyCatalogRecommendation = () => {
    const rec = catalog.recommendation;
    if (!rec) return;
    const { patch: recPatch, appliedFields } = buildCatalogPatch(draft, rec);
    if (appliedFields.length === 0) return;
    patch(recPatch);
    setCatalogApplied(true);
  };

  const isChat = draft.modelType === "chat";
  const setDefaultable = canEdit && canSetModelDefault(model, provider.enabled);
  const dirty = modelRowDirty(draft, model);
  const editorCopy = MODEL_EDITOR_COPY[language] ?? MODEL_EDITOR_COPY.zh;
  const catalogRec = catalog.recommendation;
  const catalogSummary = catalogRec
    ? summarizeCatalogRecommendation(catalogRec, {
        contextSuffix: editorCopy.catalogContextSuffix,
        outputSuffix: editorCopy.catalogOutputSuffix,
        visionTag: editorCopy.catalogVisionTag,
        toolsTag: editorCopy.catalogToolsTag,
        reasoningTag: editorCopy.catalogReasoningTag,
        embeddingTag: editorCopy.catalogEmbeddingTag,
      })
    : "";
  const catalogHasDiff = catalogRec
    ? hasCatalogDifferences(draft, catalogRec)
    : false;
  const showCatalogHint = Boolean(
    expanded &&
    catalogRec &&
    catalogSummary &&
    (catalogHasDiff || catalogApplied),
  );
  const overflow = exceedsRecommendedMaxOutput(model);
  const maxOutputCeiling = formatMaxOutputTokens(
    resolveDraftMaxOutputCeiling(draft),
  );
  const fallbackCandidates = allModels.filter(
    (item) =>
      item.id !== model.id &&
      (item.modelType === "embedding" ? "embedding" : "chat") ===
        draft.modelType,
  );
  // 收起态摘要：只列可观测事实（类型 / 上下文 / 输出 / 能力 / 档位），状态用标签单独表达。
  const tags: string[] = [];
  if (model.modelType === "embedding") {
    tags.push(copy.embeddingTag);
    tags.push(copy.modelSummaryContext(model.contextWindow || "-"));
  } else {
    if (model.supportsVision) tags.push(copy.modelSummaryVision);
    if (model.supportsTools) tags.push(copy.modelSummaryTools);
    tags.push(copy.modelSummaryContext(model.contextWindow || "-"));
    if (typeof model.maxOutput === "number")
      tags.push(
        copy.modelSummaryOutput(formatMaxOutputTokens(model.maxOutput)),
      );
    if (model.reasoningLevels.length)
      tags.push(copy.modelSummaryReasoning(model.reasoningLevels.length));
  }

  const statusText = testResult
    ? testResult.ok
      ? copy.modelTestOk(testResult.latencyMs)
      : copy.modelTestFail
    : copy.modelNotTested;

  // 停用 / 删除收敛进更多菜单；能力位仍逐项门控（前端只装配不判权）。
  const modelActionItems: NonNullable<MenuProps['items']> = [];
  if (canEdit) {
    modelActionItems.push({
      key: "toggle-model",
      label: model.enabled ? copy.confirmDisable : copy.confirmEnable,
      icon: <AppIcon icon={Power} size={14} />,
      disabled: !provider.enabled,
      title: provider.enabled ? undefined : copy.providerDisabledHint,
      onClick: () => onToggleEnabled(model, !model.enabled),
    });
  }
  if (canDelete) {
    modelActionItems.push({
      key: "delete-model",
      label: copy.deleteModel,
      icon: <AppIcon icon={Trash2} size={14} />,
      danger: true,
      onClick: () => onDelete(model),
    });
  }

  return (
    <div
      className={[
        "mcfg-row",
        expanded ? "is-open" : "",
        model.enabled ? "" : "is-off",
        model.isDefault ? "is-default" : "",
      ]
        .filter(Boolean)
        .join(" ")}
      data-model-id={model.id}
      data-model-name={model.name}
      data-default={model.isDefault ? "true" : undefined}
    >
      <div className="mcfg-row-head">
        <button
          type="button"
          className="mcfg-row-toggle"
          aria-expanded={expanded}
          aria-controls={fieldId("form")}
          title={expanded ? copy.closeModel : copy.openModel}
          onClick={onToggleExpand}
        >
          <span className="mcfg-row-chevron" aria-hidden="true" />
          <span className="mcfg-row-name">{model.name}</span>
          <span className="mcfg-row-id mono-sm">
            {model.modelId || copy.modelIdPlaceholder}
          </span>
        </button>
        <div className="mcfg-row-tags">
          {/* 默认标记排最前、用品牌实底：它是这一行最该被一眼看到的事实，不混在能力标签里（WHTEST-1229）。 */}
          {model.isDefault ? (
            <span className="tag mcfg-default-tag">{copy.defaultTag}</span>
          ) : null}
          {tags.map((tag) => (
            <span className="tag" key={tag}>
              {tag}
            </span>
          ))}
          {overflow ? (
            <span
              className="tag tag--warning"
              title={copy.maxOutputHint(
                formatMaxOutputTokens(overflow.recommended),
              )}
            >
              {"".concat(
                copy.modelSummaryOutput(
                  formatMaxOutputTokens(overflow.configured),
                ),
                " > ",
                formatMaxOutputTokens(overflow.recommended),
              )}
            </span>
          ) : null}
          <Tag
            className={
              model.enabled
                ? "status status--success"
                : "status status--warning"
            }
            color={model.enabled ? "success" : "warning"}
          >
            {model.enabled ? copy.enabled : copy.disabledTag}
          </Tag>
        </div>
        <div className="mcfg-row-actions">
          <span
            className={
              testResult
                ? testResult.ok
                  ? "mcfg-test-note mcfg-test-ok"
                  : "mcfg-test-note mcfg-test-fail"
                : "mcfg-test-note mcfg-test-idle"
            }
            role="status"
          >
            {statusText}
          </span>
          {canTest ? (
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => onTest(model)}
              disabled={testing || saving}
            >
              <ModelConfigPlayIcon />
              {testing ? copy.testingModel : copy.testModel}
            </button>
          ) : null}
          {canTest ? (
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => onTestTools(model)}
              disabled={testing || toolsTesting || saving}
              title={copy.testModelTools}
            >
              <ModelConfigPlayIcon />
              {toolsTesting ? copy.testingModelTools : copy.testModelTools}
            </button>
          ) : null}
          {/* 一键切换默认（WHTEST-1229）：可逆、不影响可用性，所以不走二次确认；进行中时这一行的写动作互斥。 */}
          {setDefaultable ? (
            <button
              type="button"
              className="btn btn-sm btn-ghost mcfg-set-default"
              onClick={() => onSetDefault(model)}
              disabled={settingDefault || saving}
            >
              {settingDefault ? copy.setDefaultBusy : copy.setDefault}
            </button>
          ) : null}
          {modelActionItems.length > 0 ? (
            <Dropdown menu={{ items: modelActionItems }} trigger={['click']}>
              <Button
                htmlType="button"
                aria-label={`${copy.providerActions}: ${model.name}`}
                icon={<AppIcon icon={Ellipsis} size={14} />}
                type="text"
                size="small"
              />
            </Dropdown>
          ) : null}
        </div>
      </div>

      {expanded ? (
        <form
          className="mcfg-row-form"
          id={fieldId("form")}
          noValidate
          onSubmit={(event) => {
            event.preventDefault();
            submit();
          }}
        >
          {localError || error ? (
            <div
              className="callout callout--danger mcfg-dialog-error"
              role="alert"
            >
              {localError || error}
            </div>
          ) : null}
          {overflow ? (
            // WHTEST-816：只是提示、不拦截——配置值原样发往上游，超出 models.dev 推荐值时让管理员看见并自行决定。
            <div
              className="callout callout--warning mcfg-overflow-warning"
              role="status"
            >
              {copy.maxOutputOverflow(
                formatMaxOutputTokens(overflow.configured),
                formatMaxOutputTokens(overflow.recommended),
              )}
            </div>
          ) : null}
          {showCatalogHint ? (
            <div className="mcfg-catalog-hint" role="status" aria-live="polite">
              <span className="mcfg-catalog-text">
                {catalogApplied && !catalogHasDiff
                  ? editorCopy.catalogApplied
                  : editorCopy.catalogRecommended(catalogSummary)}
              </span>
              {canEdit && catalogHasDiff ? (
                <button
                  type="button"
                  className="mcfg-catalog-apply"
                  onClick={applyCatalogRecommendation}
                >
                  {editorCopy.catalogApplyAction}
                </button>
              ) : null}
            </div>
          ) : null}

          {/* 没有编辑点的用户：整张表单只读（fieldset 的 disabled 作用于其内全部控件）。 */}
          <fieldset className="mcfg-row-fields" disabled={!canEdit || saving}>
            <div className="mcfg-row-grid">
              <div className="field">
                <label className="field-label" htmlFor={fieldId("name")}>
                  {copy.name}{" "}
                  <span className="req" aria-hidden="true">
                    *
                  </span>
                </label>
                <input
                  className="input"
                  id={fieldId("name")}
                  type="text"
                  required
                  value={draft.name}
                  aria-invalid={invalidField === "name" || undefined}
                  placeholder={copy.namePlaceholder}
                  onChange={(event) => patch({ name: event.target.value })}
                />
              </div>

              <div className="field">
                <label className="field-label" htmlFor={fieldId("model-id")}>
                  {copy.modelId}{" "}
                  <span className="req" aria-hidden="true">
                    *
                  </span>
                </label>
                <input
                  className="input mono-sm"
                  id={fieldId("model-id")}
                  type="text"
                  required
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  value={draft.modelId}
                  aria-invalid={invalidField === "model-id" || undefined}
                  placeholder={copy.modelIdPlaceholder}
                  onChange={(event) => patch({ modelId: event.target.value })}
                />
              </div>

              <div className="field">
                <label className="field-label" htmlFor={fieldId("context")}>
                  {copy.contextWindow}
                </label>
                <input
                  className="input"
                  id={fieldId("context")}
                  type="text"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  value={draft.contextWindow}
                  placeholder={copy.contextWindowPlaceholder}
                  onChange={(event) =>
                    patch({ contextWindow: event.target.value })
                  }
                />
              </div>

              <div className="field">
                <label className="field-label" htmlFor={fieldId("max-output")}>
                  {copy.maxOutput}
                </label>
                <input
                  className="input"
                  id={fieldId("max-output")}
                  type="text"
                  inputMode="numeric"
                  value={draft.maxOutput}
                  aria-describedby={fieldId("max-output-hint")}
                  aria-invalid={invalidField === "max-output" || undefined}
                  onChange={(event) => patch({ maxOutput: event.target.value })}
                />
                <span className="field-hint" id={fieldId("max-output-hint")}>
                  {copy.maxOutputHint(maxOutputCeiling)}
                </span>
              </div>
            </div>

            <div className="mcfg-cap-grid">
              <Checkbox
                checked={model.enabled}
                onChange={() => onToggleEnabled(model, !model.enabled)}
              >
                {copy.enabled}
              </Checkbox>
              <Checkbox
                checked={draft.supportsTools}
                disabled={!isChat}
                onChange={(event) => patch({ supportsTools: event.target.checked })}
              >
                {copy.supportsTools}
              </Checkbox>
              <Checkbox
                checked={draft.supportsVision}
                disabled={!isChat}
                onChange={(event) => patch({ supportsVision: event.target.checked })}
              >
                {copy.supportsVision}
              </Checkbox>
              <Checkbox
                checked={draft.stream}
                disabled={!isChat}
                onChange={(event) => patch({ stream: event.target.checked })}
              >
                {copy.stream}
              </Checkbox>
            </div>

            {isChat ? (
              <ModelConfigLevelPicker
                extraOptions={model.reasoningLevels}
                selected={draft.reasoningLevels}
                defaultLevel={draft.defaultReasoningLevel}
                onToggle={appendLevel}
                onChangeDefault={(level) =>
                  patch({ defaultReasoningLevel: level })
                }
              />
            ) : null}

            {isChat && draft.reasoningLevels.length ? (
              <fieldset className="mcfg-fieldset">
                <legend className="mcfg-legend">{copy.levelMapping}</legend>
                <div className="mcfg-row-map">
                  {draft.reasoningLevels.map((level) => {
                    const id = fieldId("map-" + level);
                    return (
                      <div className="field mcfg-row-map-field" key={level}>
                        <label className="field-label" htmlFor={id}>
                          {level}
                        </label>
                        <input
                          className="input mono-sm"
                          id={id}
                          type="text"
                          autoCorrect="off"
                          autoCapitalize="none"
                          spellCheck={false}
                          aria-label={copy.levelMappingAria(level)}
                          value={draft.levelMapping[level] || ""}
                          placeholder={copy.levelMappingPlaceholder}
                          onChange={(event) =>
                            patch({
                              levelMapping: {
                                ...draft.levelMapping,
                                [level]: event.target.value,
                              },
                            })
                          }
                        />
                      </div>
                    );
                  })}
                </div>
                <span className="field-hint">{copy.levelMappingHint}</span>
              </fieldset>
            ) : null}

            <fieldset className="mcfg-fieldset">
              {/* WHTEST-1051：向量模型没有「每轮最大步数」字段，运行时分组标题不得含「步数」。 */}
              <legend className="mcfg-legend">
                {isChat ? copy.runtimeLegend : copy.runtimeLegendEmbedding}
              </legend>
              <div className="mcfg-advanced-grid">
                <div className="field">
                  <label className="field-label" htmlFor={fieldId("timeout")}>
                    {copy.timeout}
                  </label>
                  <input
                    className="input"
                    id={fieldId("timeout")}
                    type="text"
                    inputMode="numeric"
                    value={draft.timeout}
                    aria-invalid={invalidField === "timeout" || undefined}
                    onChange={(event) => patch({ timeout: event.target.value })}
                  />
                </div>
                <div className="field">
                  <label
                    className="field-label"
                    htmlFor={fieldId("concurrency")}
                  >
                    {copy.concurrency}
                  </label>
                  <input
                    className="input"
                    id={fieldId("concurrency")}
                    type="text"
                    inputMode="numeric"
                    value={draft.concurrency}
                    aria-invalid={invalidField === "concurrency" || undefined}
                    onChange={(event) =>
                      patch({ concurrency: event.target.value })
                    }
                  />
                </div>
              </div>
            </fieldset>

            {isChat ? (
              <fieldset className="mcfg-fieldset">
                <legend className="mcfg-legend">{copy.samplingLegend}</legend>
                <div className="mcfg-sampling-grid">
                  <div className="field">
                    <label
                      className="field-label"
                      htmlFor={fieldId("temperature")}
                    >
                      {copy.temperature}
                    </label>
                    <input
                      className="input"
                      id={fieldId("temperature")}
                      type="text"
                      inputMode="decimal"
                      value={draft.temperature}
                      aria-invalid={invalidField === "temperature" || undefined}
                      onChange={(event) =>
                        patch({ temperature: event.target.value })
                      }
                    />
                  </div>
                  <div className="field">
                    <label className="field-label" htmlFor={fieldId("top-p")}>
                      {copy.topP}
                    </label>
                    <input
                      className="input"
                      id={fieldId("top-p")}
                      type="text"
                      inputMode="decimal"
                      value={draft.topP}
                      aria-invalid={invalidField === "top-p" || undefined}
                      onChange={(event) => patch({ topP: event.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label
                      className="field-label"
                      htmlFor={fieldId("max-iters")}
                    >
                      {copy.maxIters}
                    </label>
                    <input
                      className="input"
                      id={fieldId("max-iters")}
                      type="number"
                      inputMode="numeric"
                      min={MIN_MODEL_MAX_ITERS}
                      max={MAX_MODEL_MAX_ITERS}
                      step={1}
                      value={draft.maxIters}
                      aria-invalid={invalidField === "max-iters" || undefined}
                      placeholder={copy.maxItersPlaceholder(
                        DEFAULT_MODEL_MAX_ITERS,
                      )}
                      onChange={(event) =>
                        patch({ maxIters: event.target.value })
                      }
                    />
                  </div>
                </div>
              </fieldset>
            ) : null}

            <fieldset className="mcfg-fieldset">
              <legend className="mcfg-legend">{copy.fallbackLegend}</legend>
              <div className="mcfg-fallback-row">
                <Checkbox
                  checked={draft.fallbackEnabled}
                  onChange={(event) => patch({ fallbackEnabled: event.target.checked })}
                >
                  {copy.fallbackEnabled}
                </Checkbox>
                {draft.fallbackEnabled ? (
                  <div className="field mcfg-fallback-select">
                    <label
                      className="field-label"
                      htmlFor={fieldId("fallback")}
                    >
                      {copy.fallbackModel}
                    </label>
                    <Select
                      id={fieldId("fallback")}
                      value={draft.fallbackModel}
                      aria-invalid={
                        invalidField === "fallback-model" || undefined
                      }
                      onChange={(value) => patch({ fallbackModel: value })}
                      options={[
                        { value: "", label: copy.fallbackPlaceholder },
                        ...fallbackCandidates.map((item) => ({
                          value: item.id,
                          label: item.enabled
                            ? item.name
                            : item.name.concat(" (", copy.disabledTag, ")"),
                          disabled: !item.enabled,
                        })),
                      ]}
                    />
                    {fallbackCandidates.length === 0 ? (
                      <span className="field-hint">{copy.fallbackEmpty}</span>
                    ) : null}
                  </div>
                ) : fallbackCandidates.length === 0 ? (
                  <span className="field-hint">{copy.fallbackEmpty}</span>
                ) : null}
              </div>
            </fieldset>

            {isChat ? (
              <div className="field">
                <label
                  className="field-label"
                  htmlFor={fieldId("system-prompt")}
                >
                  {copy.systemPrompt}
                </label>
                <textarea
                  className="textarea mcfg-system-prompt"
                  id={fieldId("system-prompt")}
                  rows={3}
                  value={draft.systemPrompt}
                  placeholder={copy.systemPromptPlaceholder}
                  aria-invalid={invalidField === "system-prompt" || undefined}
                  onChange={(event) =>
                    patch({ systemPrompt: event.target.value })
                  }
                />
              </div>
            ) : null}
          </fieldset>

          <div className="mcfg-row-foot">
            <span className="field-hint">
              {!canEdit ? copy.readOnlyHint : dirty ? copy.unsavedHint : ""}
            </span>
            <div className="mcfg-editor-actions">
              <button
                type="button"
                className="btn"
                onClick={() => {
                  setDraft(modelRowDraft(model));
                  setLocalError(null);
                  setInvalidField(null);
                  setCatalogApplied(false);
                  onToggleExpand();
                }}
                disabled={saving}
              >
                {canEdit ? copy.cancel : copy.close}
              </button>
              {canEdit ? (
                <button
                  type="submit"
                  className="btn btn-primary"
                  disabled={saving}
                >
                  {saving ? copy.saving : copy.save}
                </button>
              ) : null}
            </div>
          </div>
        </form>
      ) : null}
    </div>
  );
}
