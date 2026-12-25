/**
 * 自定义态工具条的「添加卡片」：点开一个浮层，列出当前没显示的卡片（底座卡和已启用的插件卡），每行标题 + 「添加」，
 * 添加即按默认尺寸落到第一个空位（OverviewPage.layout.ts 的 setHidden）；全都显示着时给一句说明。
 * 关闭方式与顶栏切换器的下拉一致：点外部、Esc（焦点回到按钮）、焦点走出浮层。
 * 外观照 app.css 里顶栏 .project-dropdown 那一套（它只作用于顶栏），这里用同一组 token 写页面私有的 .ov-add-*。
 */
import { useEffect, useId, useRef, useState, type RefObject } from 'react';
import { useTheme } from '../../../host/ThemeProvider';
import { useCenteredDropdownClamp } from '../../../host/useCenteredDropdownClamp';
import { overviewCopy } from './OverviewPage.copy';
import { Button } from 'antd';


export interface AddableCard {
  id: string;
  title: string;
}

export function AddCardsPanel({
  cards,
  onAdd,
  disabled = false,
  triggerRef: externalTriggerRef,
}: {
  /** 现在没显示的卡片（addableCards 的结果），按默认顺序。 */
  cards: readonly AddableCard[];
  onAdd: (id: string) => void;
  /** 锁住（「完成」的保存在途）：按钮与面板里的「添加」都禁用。 */
  disabled?: boolean;
  /** 页面要把焦点交给触发器时用（最后一张可见卡被隐藏后）；不给就用组件自己的。 */
  triggerRef?: RefObject<HTMLButtonElement>;
}) {
  const { language } = useTheme();
  const copy = overviewCopy(language).layout;
  const panelId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const ownTriggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const triggerRef = externalTriggerRef ?? ownTriggerRef;
  const [open, setOpen] = useState(false);
  /** 锁住时面板不显示（按钮 disabled，触发器自己也点不开）。 */
  const shown = open && !disabled;
  useCenteredDropdownClamp(shown, panelRef);

  useEffect(() => {
    if (!open) return;
    const isOutside = (target: EventTarget | null) => !rootRef.current?.contains(target as Node);
    const onPointerDown = (event: PointerEvent) => {
      if (isOutside(event.target)) setOpen(false);
    };
    const onFocusIn = (event: FocusEvent) => {
      if (isOutside(event.target)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.stopPropagation();
      setOpen(false);
      triggerRef.current?.focus();
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    document.addEventListener('focusin', onFocusIn, true);
    window.addEventListener('keydown', onKeyDown, true);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown, true);
      document.removeEventListener('focusin', onFocusIn, true);
      window.removeEventListener('keydown', onKeyDown, true);
    };
  }, [open]);

  return (
    <div className="ov-add" ref={rootRef}>
      <Button
        htmlType="button"
        className="btn"
        ref={triggerRef}
        disabled={disabled}
        aria-expanded={shown}
        aria-controls={shown ? panelId : undefined}
        onClick={() => setOpen((value) => !value)}
      >
        {copy.addCards}
        <svg className="ic ov-add-caret" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <polyline points="6 9 12 15 18 9" />
        </svg>
      </Button>
      {shown ? (
        <div className="ov-add-panel" id={panelId} ref={panelRef}>
          {cards.length === 0 ? (
            <div className="ov-add-empty">{copy.allShown}</div>
          ) : (
            <div className="ov-add-list" role="group" aria-label={copy.addListAria}>
              {cards.map((card) => (
                <div key={card.id} className="ov-add-row">
                  <span className="ov-add-row-title" title={card.title}>
                    {card.title}
                  </span>
                  <Button htmlType="button" className="btn btn-sm" disabled={disabled} onClick={() => onAdd(card.id)} size="small">
                    {copy.add}
                  </Button>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : null}
    </div>
  );
}
