/**
 * 「引用」列的下拉（WHTEST-1097，2026-12-17 改版为统一组件）。
 *
 * 原生 `<input list>` + `<datalist>` 的黑色小三角不随项目样式，Chrome 还会按输入框当前值过滤建议——
 * 框里是 `main` 时只列得出 `main`。此前的自绘版（antd Input + 独立箭头 + 原生 Popover）点框体只聚焦、
 * 必须点箭头才展开，悬停还出现文本光标，与新 UI 规范下全站统一的 antd Select（代码仓库页「关联仓库」
 * 的凭据下拉同款，D31）不是一套交互。现在整体换成 antd Select：
 * - 点框体任意位置即展开全部建议（不受当前值过滤），输入时按包含关系过滤（antd 只渲染，filterOption=false，
 *   过滤 / 去重 / 分组规则仍在零依赖的 VersionsPage.refOptions.ts，语义与旧版一致）；
 * - 手输能力保留（WHTEST-1097 的契约）：输入没有精确命中任何建议的名称时，清单首位出现该项，
 *   回车 / 点击即选中——服务端建议最多 500 条（truncated），长尾分支与完整 `refs/...` 名称仍可手输；
 *   antd 关闭清单即清搜索词（旧版输入框逐键提交），所以清单关闭时把手输入草稿补提交一次（WHTEST-1808），
 *   本次展开里选过项则不覆盖刚选的值；搜索词按 255 截断（与服务端校验一致，WHTEST-1811）。
 * - 分支 / 标签分组沿用旧规则：两种都有才出标题（showRefGroupHeads）；同名只留分支（refOptions 去重），
 *   否则两个同值选项无法区分选中了哪一类。空态与读取中的文案经 notFoundContent 走本模块词典
 *   （不用 antd 默认「无数据」，refNoMatch 不是死文案）；选项与触发器都带完整名称的 title（长名截断后悬停可见）。
 *
 * 弹层由 antd portal 到 body（z-index 在 AppDialog 的 antd Modal 之上），不被 `.table-wrap` 裁切；
 * truncated 提示经 popupRender 追加在清单底部（portal 落在 body，样式类不带 .versions-dialog 作用域）。
 */
import { useMemo, useRef, useState } from 'react';
import { clampRefInput, refOptions, showRefGroupHeads } from './VersionsPage.refOptions';
import { Select, type SelectProps } from 'antd';

export interface RefPickerCopy {
  refBranches: string;
  refTags: string;
  /** 输入的关键字过滤不到任何分支（antd 的空态文案）。 */
  refNoMatch: string;
  /** 服务端建议有上限时追加在清单底部的提示：可直接输入完整名称。 */
  refTruncated: string;
  /** 引用解析在途且清单为空时的提示（沿用「锚点」下拉的「读取中…」）。 */
  pickLoading: string;
}

export interface RefPickerProps {
  inputId: string;
  /** 输入框当前值（短名或完整引用名，原样提交）。 */
  value: string;
  /** 该仓库远端解析到的分支 / 标签（展开清单的全部建议）；解析没到货时为空。 */
  branches: readonly string[];
  tags: readonly string[];
  /** 服务端每个仓库最多给 500 条建议（truncated）：列不全时提示可直接输入完整名称。 */
  truncated?: boolean;
  /** 引用解析在途：清单为空时显示「读取中…」。 */
  loading?: boolean;
  disabled?: boolean;
  invalid?: boolean;
  /** 触发器与清单的可访问名称（沿用「某某 的分支」）。 */
  ariaLabel: string;
  copy: RefPickerCopy;
  /** 输入或选中一项：父组件按引用变化清已选提交并去抖取该引用的提交页。 */
  onChange: (value: string) => void;
}

export function RefPicker({
  inputId,
  value,
  branches,
  tags,
  truncated = false,
  loading = false,
  disabled = false,
  invalid = false,
  ariaLabel,
  copy,
  onChange,
}: RefPickerProps) {
  /**
   * 搜索词（antd onSearch）：驱动建议过滤与「手输值」选项；清单关闭即清空。
   * antd Select 的搜索框没有 maxLength，255 上限在这里截断（与服务端校验一致，REF_MAX_LENGTH）。
   */
  const [search, setSearch] = useState('');
  const typed = search.trim();
  /**
   * 本次展开里是否已经选中过一项：选中也是一次关闭，关闭时的「手输入草稿」不能把刚选的值盖回搜索词
   * （WHTEST-1808：手输后不回车 / 不点选直接点保存，旧版逐键写入草稿、现在必须在清单关闭时补一次提交）。
   */
  const pickedInSession = useRef(false);

  // 去重、顺序与包含过滤都交给零依赖规则（分支在前、标签在后、同名只留分支、按不区分大小写包含过滤）；
  // antd 只渲染（filterOption=false），过滤语义仍以本模块的单测为准。
  const items = useMemo(() => refOptions(branches, tags, typed), [branches, tags, typed]);
  const heads = showRefGroupHeads(items);

  const options = useMemo<NonNullable<SelectProps['options']>>(() => {
    const branchOptions = items
      .filter((item) => item.kind === 'branch')
      .map((item) => ({ value: item.value, label: item.value, title: item.value }));
    const tagOptions = items
      .filter((item) => item.kind === 'tag')
      .map((item) => ({ value: item.value, label: item.value, title: item.value }));
    // 手输的名称（没精确命中任何建议）排首位：回车 / 点击即选中。value 用原始输入（旧输入框原样提交的口径）。
    const typedOption =
      typed && !items.some((item) => item.value === typed)
        ? [{ value: search, label: search, title: search }]
        : [];
    // 两种都有才出「分支 / 标签」分组标题：只有一种时整张清单就是它，标题是多余信息（showRefGroupHeads 的旧规则）。
    if (!heads) return [...typedOption, ...branchOptions, ...tagOptions];
    return [
      ...typedOption,
      ...(branchOptions.length ? [{ label: copy.refBranches, options: branchOptions }] : []),
      ...(tagOptions.length ? [{ label: copy.refTags, options: tagOptions }] : []),
    ];
  }, [items, heads, typed, search, copy]);

  return (
    <span className="versions-ref-select-wrap" title={value}>
      <Select<string>
        className="select versions-ref-select"
        id={inputId}
        value={value}
        options={options}
        showSearch
        disabled={disabled}
        loading={loading}
        status={invalid ? 'error' : undefined}
        aria-label={ariaLabel}
        aria-invalid={invalid || undefined}
        defaultActiveFirstOption
        filterOption={false}
        notFoundContent={loading ? copy.pickLoading : copy.refNoMatch}
        onChange={(next) => {
          pickedInSession.current = true;
          onChange(next);
        }}
        onSearch={(next) => setSearch(clampRefInput(next))}
        onOpenChange={(open) => {
          if (open) {
            pickedInSession.current = false;
            return;
          }
          // 关闭清单时把没选中的手输入草稿（WHTEST-1808：旧版输入框逐键提交，点保存 / 失焦前清单先关，
          // 这里的提交先于表单的 click 事件落定）；本次展开里选过项就不再覆盖刚选的值。
          if (!pickedInSession.current && typed) onChange(search);
          setSearch('');
        }}
        popupRender={(menu) => (
          <>
            {menu}
            {truncated ? <div className="versions-ref-note">{copy.refTruncated}</div> : null}
          </>
        )}
      />
    </span>
  );
}
