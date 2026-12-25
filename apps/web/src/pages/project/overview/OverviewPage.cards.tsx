/**
 * 项目概览页的卡片：所有卡片共用的外壳（标题；自定义态下另有拖拽手柄、缩放手柄、隐藏，图表卡且有管理权时另有删除）
 * 与卡内的骨架 / 错误 / 提示，两张底座卡（版本 / 代码仓库，各自管自己的失败 / 空态；数据在页面级，隐藏再显示不重新取）。
 * 图表卡的正文在 OverviewPage.chartGallery.tsx（指标取数 + 图表渲染）。
 * 查看态卡片上没有任何操作按钮，操作只在自定义态出现（OverviewPage.layout.ts 的 LayoutState）。
 * 卡片是自由网格里的一块画布：位置与大小由布局的矩形定（`grid-column` / `grid-row`），内容去适配——放不下的裁掉，
 * 空态 / 骨架 / 失败也占满画布，所以同一张卡不会因为加载完而跳高。尺寸不设「大中小」档，最小尺寸由 `minW` / `minH` 决定。
 * 文案一律取自 OverviewPage.copy.ts；版本状态文案取 shellCopy.versionStatus。
 */
import type {
  CSSProperties,
  KeyboardEvent as ReactKeyboardEvent,
  MouseEvent as ReactMouseEvent,
  PointerEvent as ReactPointerEvent,
  ReactNode,
} from 'react';
import { AnimatedNumber } from '../../../host/AnimatedNumber';
import { shellCopy, type Language } from '../../../host/i18n';
import { useTheme } from '../../../host/ThemeProvider';
import type { VersionScope } from '../../../host/versionPreference';
import { formatOperationTs } from '../../security/OperationLogs.api';
import { configErrorMessage } from '../shared/configErrors';
import type { OverviewSummary, Version, VersionStatus } from '../shared/types';
import { overviewCopy } from './OverviewPage.copy';
import type { Box } from './OverviewPage.geom';
import { CANVAS_COLS, type Placement } from './OverviewPage.layout';
import type { ResizeEdge } from './OverviewPage.motion';
import { Button, Card, Tag } from 'antd';
import { Trash2 } from 'lucide-react';

/** 版本状态的四个固定顺序（分段条与图例按它排），不按服务端给的键遍历。 */
const VERSION_STATUSES: readonly VersionStatus[] = ['active', 'locked', 'released', 'archived'];

/** 状态 → 分段条颜色 / 状态标签类（与顶栏切换器同一套配色）。用 Map 查表：没有原型成员可撞。 */
const STATUS_COLOR = new Map<VersionStatus, string>([
  ['active', 'var(--accent)'],
  ['locked', 'var(--warning)'],
  ['released', 'var(--success)'],
  ['archived', 'var(--text-4)'],
]);
const STATUS_TAG = new Map<VersionStatus, string>([
  ['active', 'tag tag--accent'],
  ['locked', 'tag tag--warning'],
  ['released', 'tag tag--success'],
  ['archived', 'tag'],
]);
const STATUS_TAG_COLOR = new Map<VersionStatus, 'processing' | 'warning' | 'success' | 'default'>([
  ['active', 'processing'],
  ['locked', 'warning'],
  ['released', 'success'],
  ['archived', 'default'],
]);

/** 仓库卡同步失败清单的条数：固定 2 条（再多会把贴底的那一行挤出画布）。 */
const FAILING_SHOWN = 2;

/* ---------- 卡片外壳 ---------- */

export interface CardShellProps {
  id: string;
  title: string;
  /** 自定义态：显示拖拽手柄、缩放手柄、隐藏；查看态只有标题与正文。 */
  customizing: boolean;
  /** 自定义态里锁住操作（「完成」的保存在途）：手柄拿不起来、长按不算、按钮全部禁用；工具照常显示（视觉上只变灰，不闪）。 */
  locked?: boolean;
  /** 显示用的矩形（格子坐标、跨格数与最小尺寸）。 */
  placement: Placement;
  /** 当前画布列数：键盘移动 / 缩放的边界。 */
  cols: number;
  /** 能不能自由摆放：窄屏（少于标准画布的列数）里卡片按顺序重新排列，位置只读，不出拖动 / 缩放手柄。 */
  canPlace: boolean;
  /** 正被拖动 / 缩放（抬起的阴影；位移由 useGridMotion 直接写在元素上）。 */
  dragging: boolean;
  onHandlePointerDown: (event: ReactPointerEvent<HTMLElement>, id: string) => void;
  onCardPointerDown: (event: ReactPointerEvent<HTMLElement>, id: string) => void;
  onResizePointerDown: (event: ReactPointerEvent<HTMLElement>, id: string, edge: ResizeEdge) => void;
  onCardClickCapture: (event: ReactMouseEvent<HTMLElement>) => void;
  /** 键盘 / 按钮给出的新位置与尺寸（绝对格子坐标，调用方已钳好边界）。 */
  onPlace: (x: number, y: number) => void;
  onResize: (w: number, h: number) => void;
  /** 键盘手势开始（手柄上首次按键）：与指针拿起同一语义，之后的落格从手势起点重算（WHTEST-1257）。 */
  onGrab: () => void;
  /** 键盘手势结束（手柄失焦）：丢掉手势起点。 */
  onRelease: () => void;
  onHide: () => void;
  /** 删除这张卡片（项目级卡片集合写操作，对全员生效）：给值才渲染删除按钮（图表卡且有管理权时页面才传）。 */
  onDelete?: () => void;
  /** 正文自带留白（插件 iframe）：卡体不加内边距。 */
  flush?: boolean;
  /**
   * 刚被隐藏的卡片：按它最后的格子绝对定位留在栅格里淡出（OverviewPage.motion.ts 的 FLIP 不再量它），
   * 过渡完页面把它卸掉。只是为了动效——语义上它已经不在栅格里了：aria-hidden，整张卡 inert（里面的工具按钮、
   * 正文里的按钮 / iframe 都不能再聚焦；aria-hidden 只管无障碍树，pointer-events 只挡鼠标）。
   */
  ghost?: Box;
  /** z 序（布局数组顺序）：布局里卡片不重叠，它只在淡出 / 没有重叠的旧存档上起作用。 */
  z: number;
  children: ReactNode;
}

/**
 * 所有卡片的外壳：位置与大小取自 `placement`（`grid-column` / `grid-row`，自由网格按格子定位），`data-w` / `data-h`
 * 留作样式钩子。拖动走指针事件（按下手柄、或在卡片上按住不动，见 useGridMotion），缩放手柄在右边缘 / 下边缘 / 右下角；
 * 手柄还是键盘的替代操作：方向键移动一格、Shift+方向键缩放（页面在外壳里按最小尺寸与画布列数钳边界）。
 * 手柄与工具组只在自定义态渲染；保存在途时整张卡锁住（`locked`）。
 */
export function CardShell({
  id,
  title,
  customizing,
  locked = false,
  placement,
  cols,
  canPlace,
  dragging,
  onHandlePointerDown,
  onCardPointerDown,
  onResizePointerDown,
  onCardClickCapture,
  onPlace,
  onResize,
  onGrab,
  onRelease,
  onHide,
  onDelete,
  flush = false,
  ghost,
  z,
  children,
}: CardShellProps) {
  const { language } = useTheme();
  const copy = overviewCopy(language).layout;
  const handleLabel = copy.dragHandle(title);
  /** 自定义态且没锁住：手柄与卡面才接指针事件（锁住时按钮各自 disabled，手柄样式在 CSS 里变灰）。 */
  const interactive = customizing && !locked && canPlace;
  /** 方向键一格；Shift+方向键调尺寸。边界在这里钳（最小尺寸与画布列数）。 */
  const onHandleKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
    event.preventDefault();
    // 键盘与指针共用「手势起点」语义：第一次按方向键拿起这张卡（同一手势期间重复拿起是空操作），
    // 焦点离开手柄时结束——把卡片移开再移回时，被让位的卡片会回到原位（WHTEST-1257）。
    onGrab();
    const stepX = event.key === 'ArrowLeft' ? -1 : event.key === 'ArrowRight' ? 1 : 0;
    const stepY = event.key === 'ArrowUp' ? -1 : event.key === 'ArrowDown' ? 1 : 0;
    if (event.shiftKey) {
      const maxW = Math.max(placement.minW, cols - placement.x);
      onResize(
        Math.max(placement.minW, Math.min(maxW, placement.w + stepX)),
        Math.max(placement.minH, Math.min(99, placement.h + stepY)),
      );
      return;
    }
    onPlace(
      Math.max(0, Math.min(Math.max(0, cols - placement.w), placement.x + stepX)),
      Math.max(0, placement.y + stepY),
    );
  };
  return (
    <Card
      className={`ov-card${dragging ? ' is-dragging' : ''}${ghost ? ' is-leaving' : ''}`}
      data-card-id={id}
      data-w={placement.w}
      data-h={placement.h}
      data-wide={placement.w >= CANVAS_COLS ? '1' : undefined}
      data-leaving={ghost ? '' : undefined}
      style={
        ghost
          ? { position: 'absolute', left: ghost.left, top: ghost.top, width: ghost.width, height: ghost.height, zIndex: 1 }
          : {
              gridColumn: `${placement.x + 1} / span ${placement.w}`,
              gridRow: `${placement.y + 1} / span ${placement.h}`,
              // 拖动 / 缩放中的卡片浮在所有卡片与格子线之上；平时按布局数组顺序（布局里不重叠，z 只影响旧存档与淡出）。
              zIndex: dragging ? 40 : z,
            }
      }
      aria-label={title}
      aria-hidden={ghost ? true : undefined}
      /* React 18 的布尔属性要给空串才渲染得出、@types/react 18 没有 inert 这个属性，所以经展开给。 */
      {...(ghost ? { inert: '' } : {})}
      onPointerDown={interactive ? (event) => onCardPointerDown(event, id) : undefined}
      onClickCapture={onCardClickCapture}
    >
      <header className="ov-card-head">
        {customizing && canPlace ? (
          /* 拖动手柄：指针与键盘都能用（方向键移动、Shift+方向键缩放），是这张卡的位置 / 尺寸操作入口。 */
          <button
            type="button"
            className="ov-card-handle"
            aria-label={handleLabel}
            title={handleLabel}
            disabled={locked}
            onPointerDown={interactive ? (event) => onHandlePointerDown(event, id) : undefined}
            onKeyDown={interactive ? onHandleKeyDown : undefined}
            onBlur={interactive ? onRelease : undefined}
          >
            <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
              <circle cx="9" cy="6" r="1.7" />
              <circle cx="15" cy="6" r="1.7" />
              <circle cx="9" cy="12" r="1.7" />
              <circle cx="15" cy="12" r="1.7" />
              <circle cx="9" cy="18" r="1.7" />
              <circle cx="15" cy="18" r="1.7" />
            </svg>
          </button>
        ) : null}
        <h3 className="ov-card-title" title={title}>
          {title}
        </h3>
        {customizing ? (
          <div className="ov-card-tools">
            <Button
              htmlType="button"
              className="btn btn-sm btn-ghost btn-icon"
              disabled={locked}
              aria-label={copy.hide(title)}
              title={copy.hide(title)}
              onClick={onHide}
              type="text"
              size="small"
            >
              <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
                <line x1="18" y1="6" x2="6" y2="18" />
                <line x1="6" y1="6" x2="18" y2="18" />
              </svg>
            </Button>
            {onDelete ? (
              /* 图表卡的删除：项目级卡片集合写操作（对全员生效），经确认框后保存卡片集合。 */
              <Button
                htmlType="button"
                className="btn btn-sm btn-ghost btn-icon"
                disabled={locked}
                aria-label={copy.deleteCard(title)}
                title={copy.deleteCard(title)}
                onClick={onDelete}
                type="text"
                size="small"
              >
                <Trash2 className="ic" aria-hidden="true" focusable="false" />
              </Button>
            ) : null}
          </div>
        ) : null}
      </header>
      <div className={`ov-card-body${flush ? ' ov-card-body--flush' : ''}`}>{children}</div>
      {customizing && canPlace ? (
        /* 缩放手柄：纯指针操作（键盘走手柄上的 Shift+方向键），不参与无障碍树。 */
        <>
          <span
            className="ov-resize ov-resize--e"
            aria-hidden="true"
            onPointerDown={interactive ? (event) => onResizePointerDown(event, id, 'e') : undefined}
          />
          <span
            className="ov-resize ov-resize--s"
            aria-hidden="true"
            onPointerDown={interactive ? (event) => onResizePointerDown(event, id, 's') : undefined}
          />
          <span
            className="ov-resize ov-resize--se"
            aria-hidden="true"
            onPointerDown={interactive ? (event) => onResizePointerDown(event, id, 'se') : undefined}
          />
        </>
      ) : null}
    </Card>
  );
}

/* ---------- 卡内状态 ---------- */

export function CardSkeleton({ label }: { label: string }) {
  return (
    <div className="ov-skeleton" aria-busy="true">
      <span className="ov-muted">{label}</span>
      <span className="skeleton ov-sk" />
      <span className="skeleton ov-sk ov-sk--short" />
    </div>
  );
}

/** 加载失败：一句事实 + 原因 + 重试。失败时不显示空态，否则会把「没加载到」说成「还没有」。 */
export function CardError({
  text,
  failure,
  onRetry,
  language,
}: {
  text: string;
  failure: unknown;
  onRetry: () => void;
  language: Language;
}) {
  const retry = overviewCopy(language).retry;
  return (
    <div className="callout callout--danger ov-callout" role="alert">
      <div className="ov-callout-text">
        <span>{text}</span>
        <div>{configErrorMessage(failure, language)}</div>
      </div>
      <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
        {retry}
      </Button>
    </div>
  );
}

/** 空态或一句说明（没有当前版本、没有可对比的上一版、接口未交付）：不报错。 */
export function CardNote({ title, desc }: { title: string; desc?: string }) {
  return (
    <div className="empty empty--compact">
      <span className="empty-title">{title}</span>
      {desc ? <span className="empty-desc">{desc}</span> : null}
    </div>
  );
}

function CardStat({ value, label }: { value: number | string; label: string }) {
  return (
    <div className="ov-stat">
      <span className="ov-stat-value">
        {typeof value === 'number' ? <AnimatedNumber value={value} /> : value}
      </span>
      <span className="ov-stat-label">{label}</span>
    </div>
  );
}

/* ---------- 底座卡：版本 ---------- */

/** 汇总接口的状态（版本卡与仓库卡共用一次请求）：`data` 为 null 且 `failure` 为 null = 加载中。 */
export interface SummaryState {
  data: OverviewSummary | null;
  failure: unknown;
}

export function VersionsCard({
  state,
  current,
  scope,
  onRetry,
}: {
  state: SummaryState;
  current: Version | null;
  /** 顶栏切换器的版本范围：「全部版本」下生效版本是跟随的最新非归档版本，页脚标签随之换成「最新版本」。 */
  scope: VersionScope;
  onRetry: () => void;
}) {
  const { language } = useTheme();
  const copy = overviewCopy(language);
  const c = copy.cards.versions;
  if (state.failure !== null) {
    return <CardError text={copy.summaryLoadFailed} failure={state.failure} onRetry={onRetry} language={language} />;
  }
  if (state.data === null) return <CardSkeleton label={copy.loading} />;
  const { total, byStatus } = state.data.versions;
  if (total === 0) return <CardNote title={c.empty} />;
  const labels = shellCopy(language).versionStatus;
  const segments = VERSION_STATUSES.map((status) => ({ status, count: byStatus[status] ?? 0 }));
  return (
    <>
      <div className="ov-big">
        <span className="ov-big-value">
          <AnimatedNumber value={total} />
        </span>
        <div className="ov-bar" aria-hidden="true">
          {segments
            .filter((segment) => segment.count > 0)
            .map((segment) => (
              <i
                key={segment.status}
                style={{ width: `${(segment.count / total) * 100}%`, '--c': STATUS_COLOR.get(segment.status) } as CSSProperties}
              />
            ))}
        </div>
      </div>
      <div className="legend">
        {segments.map((segment) => (
          <span key={segment.status} className="legend-item">
            <span className="legend-dot" style={{ '--c': STATUS_COLOR.get(segment.status) } as CSSProperties} />
            {labels[segment.status]}
            <span className="legend-value">{segment.count}</span>
          </span>
        ))}
      </div>
      <div className="ov-current ov-foot">
        <span className="ov-muted">{scope === 'all' ? c.latestLabel : c.currentLabel}</span>
        {current ? (
          <>
            <span className="ov-current-name" title={current.name}>
              {current.name}
            </span>
            <Tag color={STATUS_TAG_COLOR.get(current.status) ?? 'default'} className={STATUS_TAG.get(current.status) ?? 'tag'}>
              {Object.prototype.hasOwnProperty.call(labels, current.status) ? labels[current.status] : current.status}
            </Tag>
          </>
        ) : (
          <span className="ov-muted">{c.noCurrent}</span>
        )}
      </div>
    </>
  );
}

/* ---------- 底座卡：代码仓库 ---------- */

export function ReposCard({ state, onRetry }: { state: SummaryState; onRetry: () => void }) {
  const { language, dateFormat } = useTheme();
  const copy = overviewCopy(language);
  const c = copy.cards.repos;
  if (state.failure !== null) {
    return <CardError text={copy.summaryLoadFailed} failure={state.failure} onRetry={onRetry} language={language} />;
  }
  if (state.data === null) return <CardSkeleton label={copy.loading} />;
  const { total, ok, failed, syncing, lastSyncedAt, failing } = state.data.repos;
  if (total === 0) return <CardNote title={c.empty} />;
  return (
    <>
      <div className="ov-stats">
        <CardStat value={total} label={c.total} />
        <CardStat value={ok} label={c.ok} />
        <CardStat value={failed} label={c.failed} />
      </div>
      {failing.length > 0 ? (
        <ul className="ov-list plain-list plain-list--tight" aria-label={c.failingTitle}>
          {/* 固定画布只放得下几条：多出的不列，总数在「同步失败」那个数里。 */}
          {failing.slice(0, FAILING_SHOWN).map((repo) => (
            <li key={repo.id}>
              <span className="ov-list-name" title={repo.name}>
                {repo.name}
              </span>
              {repo.error ? (
                <span className="ov-list-sub">{configErrorMessage(repo.error, language)}</span>
              ) : null}
            </li>
          ))}
        </ul>
      ) : null}
      {/* 贴在画布底部：上面是数字与失败的清单，一行高的卡里上下有着落。 */}
      <div className="ov-row ov-foot">
        <span className="ov-muted">{c.lastSynced}</span>
        <span>{lastSyncedAt ? formatOperationTs(lastSyncedAt, dateFormat) : c.neverSynced}</span>
        {syncing > 0 ? <Tag color="default" className="tag">{c.syncing(syncing)}</Tag> : null}
      </div>
    </>
  );
}
