/**
 * 「锚点」列的提交下拉（WHTEST-1110，2026-12-17 改版为统一组件）。
 *
 * 原生 `<select>` 的「更早的提交…」是动作项：选中它必然关闭清单，追加的一页要重新打开才看得到。
 * 此前的自绘版（antd Button 触发器 + 原生 Popover 弹层）解决了滚动追加，但不是新 UI 规范下全站统一的
 * antd Select（「引用」列、代码仓库页凭据下拉同款，D31）。现在整体换成 antd Select：
 * - 滚动懒加载保留：清单滚到距底部不足一档按 nextOffset 自动追加下一页，清单保持打开。「该不该再取」
 *   仍在零依赖的 VersionsPage.commitOptions.ts（menuWantsMore：在途 / 失败 / 已请求过这一页都不重复发，
 *   `requested` 记下请求过的 offset）。滚动事件挂在 popupRender 的包裹层上（scroll 不冒泡，React 的
 *   capture 合成事件收得到）；清单短到滚不动时滚动事件不会来——打开与每页到货的一拍对弹层里的虚拟滚动
 *   容器（antd 6 的 .ant-select-dropdown-list-holder）主动查一次几何，把下一页续上。
 * - 「保持当前锚点 abc1234」/「分支最新提交」仍居清单首位，合成规则在 commitOptions；value 空串 =
 *   上送不带 sha（语义在 pickCell / formRows）。antd 只负责渲染与开合键盘，不做取数决定。
 * - 第一页在途：下拉禁用，清单只给一个禁用占位项显示「读取中…」（触发器随之显示同一文案）；追加页在途
 *   经 popupRender 在清单底部追加「读取中…」提示（弹层 portal 到 body，样式类不带弹窗作用域）。
 * - 引用一变（refName）旧清单作废、第一页在途 / 失败 / 禁用时收起清单（旧契约）：open 受控。
 *   Esc 关清单不关整个版本弹窗、Enter 选中、方向键移动高亮由 antd Select 自带，不再自管键盘。
 * - 选中的提交不在已加载的页里（重新取过第一页）：补一项它的短 SHA，触发器显示它而不把第一项冒充成选中项；
 *   选项与触发器都带 title（长标题截断后悬停可见）。
 */
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Select, type SelectProps } from 'antd';
import { menuWantsMore, type CommitPickOption } from './VersionsPage.commitOptions';

export interface CommitPickerProps {
  /** 选中的提交：空串 = 第一项（保持当前锚点 / 分支最新提交）。 */
  value: string;
  /** 触发器上显示的文字（与选中项一致；选中项不在已加载的页里时由父组件给短 SHA）。 */
  valueLabel: string;
  options: readonly CommitPickOption[];
  /** 清单对应的引用：引用一变旧清单作废，收起清单（父组件随即重新取第一页）。 */
  refName: string;
  /** 取数在途（第一页或追加页）。 */
  loading: boolean;
  /** 已取到的提交条数：在途且为 0 是第一页还没到（下拉禁用并显示「读取中…」）。 */
  itemCount: number;
  /** 下一页游标；null = 没有更早的提交。 */
  nextOffset: number | null;
  /** 上一次取数失败：先不自动追加（行内已有原因与「重试」）。 */
  failed: boolean;
  disabled?: boolean;
  /** 下拉与清单的可访问名称（沿用「某某 锚定的提交」）。 */
  ariaLabel: string;
  loadingLabel: string;
  /** 滚到清单底部时追加下一页。 */
  onLoadMore: () => void;
  /** 选中一项。 */
  onChange: (value: string) => void;
}

export function CommitPicker({
  value,
  valueLabel,
  options,
  refName,
  loading,
  itemCount,
  nextOffset,
  failed,
  disabled = false,
  ariaLabel,
  loadingLabel,
  onLoadMore,
  onChange,
}: CommitPickerProps) {
  const [open, setOpen] = useState(false);
  /** 已经为哪一页发过请求：成功前 nextOffset 不变，用它挡住连续滚动事件的重复请求。 */
  const requested = useRef<number | null>(null);
  /** popupRender 包裹层的 ref：打开 / 每页到货的一拍对虚拟滚动容器主动查一次几何。 */
  const menuWrapRef = useRef<HTMLDivElement | null>(null);

  /** 第一页还没到：与原来的 select 一致，下拉禁用并显示「读取中…」。 */
  const pending = loading && itemCount === 0;

  /** 按一份滚动几何决定要不要追加下一页；`requested` 挡住同一页的重复请求。 */
  const loadMoreIfDue = (scrollHeight: number, scrollTop: number, clientHeight: number) => {
    if (!open || disabled || nextOffset === null) return;
    if (
      !menuWantsMore({
        nextOffset,
        requestedOffset: requested.current,
        loading,
        failed,
        scrollHeight,
        scrollTop,
        clientHeight,
      })
    ) {
      return;
    }
    requested.current = nextOffset;
    onLoadMore();
  };

  // 清单换了引用（旧页作废）：收起清单，父组件随即按新引用重取第一页；旧游标一并作废。
  useEffect(() => {
    setOpen(false);
    requested.current = null;
  }, [refName]);
  // 第一页在途 / 失败 / 禁用（旧契约）：收起清单，行内另有原因与「重试」。
  useEffect(() => {
    if (open && (pending || disabled || failed)) setOpen(false);
  }, [open, pending, disabled, failed]);
  /**
   * 第一页重新取数就作废旧游标：引用框输入后又改回原值只触发一次同引用的第一页重取（refName 不变），
   * 旧 requested（如 50）会与重取后又是 50 的 nextOffset 相等，懒加载就再也追加不出来（WHTEST-1110 守护）。
   */
  useEffect(() => {
    if (pending) requested.current = null;
  }, [pending]);

  // 打开与每页到货的一拍：清单短到滚不动时滚动事件永远不会来，对弹层里的虚拟滚动容器主动查一次。
  // 容器类名是 antd 6 的 ant-select-dropdown-list-holder（rc-select OptionList 给虚拟列表传
  // prefixCls=ant-select-dropdown-list，virtual-list 的滚动元素是其 -holder）；查不到就不查，
  // 只认真实滚动事件，不拿没有滚动的包裹层瞎猜。
  useLayoutEffect(() => {
    if (!open) return;
    const raf = window.requestAnimationFrame(() => {
      const scroller = menuWrapRef.current?.querySelector<HTMLElement>('.ant-select-dropdown-list-holder');
      if (scroller) loadMoreIfDue(scroller.scrollHeight, scroller.scrollTop, scroller.clientHeight);
    });
    return () => window.cancelAnimationFrame(raf);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, options.length, loading]);

  /** 弹层内的滚动（scroll 不冒泡，React 的 capture 合成事件在包裹层收得到）。 */
  const onScrollCapture = (event: React.UIEvent<HTMLDivElement>) => {
    const el = event.target instanceof HTMLElement ? event.target : event.currentTarget;
    loadMoreIfDue(el.scrollHeight, el.scrollTop, el.clientHeight);
  };

  const selectOptions = useMemo<NonNullable<SelectProps['options']>>(() => {
    // 占位项的 value 跟随当前值：首页重取在途且选中值非空（取消勾选再勾选）时，触发器也显示「读取中…」
    // 而不是没有匹配选项时裸露的原始 SHA（WHTEST-1839）。
    if (pending) return [{ value, label: loadingLabel, disabled: true, title: loadingLabel }];
    const list = options.map((option) => ({ value: option.value, label: option.label, title: option.label }));
    // 选中的提交不在已加载的页里（重新取过第一页）：补一项它的短 SHA，不把第一项冒充成选中项。
    if (value && !options.some((option) => option.value === value)) {
      list.push({ value, label: valueLabel, title: valueLabel });
    }
    return list;
  }, [pending, loadingLabel, options, value, valueLabel]);

  return (
    <span className="versions-anchor-select-wrap" title={valueLabel}>
      <Select<string>
        className="select versions-anchor-select"
        value={value}
        options={selectOptions}
        open={open}
        onOpenChange={setOpen}
        // 追加页（清单长度变化）会让 rc-select 把键盘高亮重置回首项，此时按 Enter 会静默把锚点改回首项
        // （WHTEST-1847）。关掉 defaultActiveFirstOption 后重置为「无高亮」：Enter 不动作、方向键从头上/从尾下
        // 正常导航；打开清单时 rc-select 单选仍有按当前值滚动并高亮选中项的效果，打开行为不受影响。
        defaultActiveFirstOption={false}
        onChange={onChange}
        disabled={disabled || pending}
        loading={loading}
        aria-label={ariaLabel}
        notFoundContent={loadingLabel}
        popupRender={(menu) => (
          <div ref={menuWrapRef} className="versions-anchor-popup" onScrollCapture={onScrollCapture}>
            {menu}
            {loading && itemCount > 0 ? <div className="versions-ref-note">{loadingLabel}</div> : null}
          </div>
        )}
      />
    </span>
  );
}
