import { useEffect, useId, useRef, useState } from 'react';
import { projectPath } from '../projectRouteMeta';
import { navigate, useLocationPath } from '../router';
import { useConfigCaps } from '../pages/project/shared/useConfigCaps';
import { shellCopy } from './i18n';
import { useProjectLayer } from './projectLayerContext';
import { useTheme } from './ThemeProvider';
import { useCenteredDropdownClamp } from './useCenteredDropdownClamp';
import { bindVersionSwitcherDismiss } from './versionSwitcherDismiss';
import { useCurrentVersion, useProjectVersions } from './versionContext';
import { Button, Tag } from 'antd';

const VERSION_STATUS_COLOR: Record<string, 'processing' | 'warning' | 'success' | 'default'> = {
  active: 'processing',
  locked: 'warning',
  released: 'success',
  archived: 'default',
};


/**
 * 顶栏版本切换器（仅项目层渲染）：挂在项目切换器右侧并排，按钮显示「我正在看哪个版本」
 * （偏好按用户 × 项目记在浏览器本地，见 versionContext.ts）。下拉第一项是「全部版本」（默认，跟随最新的非归档版本），
 * 其后是全部版本（含已归档，带状态标签）；选中某个版本只看它的增量，列表长了在下拉里滚动。选中即切换，不发任何写请求。
 * 零版本时下拉里只有「新建版本」一个动作（有 project.version.manage 才显示），点了跳版本控制页；下拉只负责切换，不放入口动作。
 * 重拉失败时按钮换失败文案、下拉里给失败提示；上一次成功的结果是空的（lastSuccessEmpty）就仍留「新建版本」入口——
 * 它只是跳转、不是写，不从鼠标下收走。
 *
 * 下拉是一组可 Tab 到的按钮（导航，不是菜单），关闭方式：点外部、Esc（焦点回到按钮）、选中、焦点移出、路由变化。
 * 项目层的内容区（含插件自己弹出的抽屉）在插件 iframe 里，点它宿主 document 收不到 pointerdown——这一路由 window
 * 失焦补判（WHTEST-1245，判定与绑定都在零依赖的 versionSwitcherDismiss.ts）。
 * 两个切换器不需要互相协调：点另一个触发器时的 pointerdown / focusin 会收起这一个。
 */
export function VersionSwitcher() {
  const { language } = useTheme();
  const t = shellCopy(language);
  const { projectId, project, status } = useProjectLayer();
  const { canVersion } = useConfigCaps();
  const { versions, loading, failed, lastSuccessEmpty, refresh } = useProjectVersions();
  const { scope, selectedId, setAllVersions, setCurrent } = useCurrentVersion();
  const path = useLocationPath();
  const menuId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  useCenteredDropdownClamp(open, panelRef);

  // 每次打开都重新拉一次：新建 / 归档 / 删除后的结果立即可见（在途请求共享，不重复发）。
  useEffect(() => {
    if (open) refresh();
  }, [open, refresh]);

  // 路由变化（浏览器前进 / 后退等）时收起。
  useEffect(() => {
    setOpen(false);
  }, [path]);

  // 打开期间的四路收起信号都在零依赖叶子里：宿主内的点外部 / 焦点移出、焦点进了插件 iframe（它的点击到不了
  // 宿主 document，靠 window 失焦补判）、Esc（焦点回到按钮）。
  useEffect(() => {
    if (!open) return;
    return bindVersionSwitcherDismiss({
      root: () => rootRef.current,
      dismiss: () => setOpen(false),
      escape: () => {
        setOpen(false);
        triggerRef.current?.focus();
      },
    });
  }, [open]);

  // 平台层不渲染；项目不存在 / 无权访问 / 加载失败时内容区已是不可用页，顶栏也不放一个注定失败的切换器。
  if (!projectId || status === 'not_found' || status === 'forbidden' || status === 'error') return null;

  // 全部版本都列出（含已归档，行上带「已归档」状态标签）；已归档的版本也可以选中、固定看它的增量。
  const items = versions;
  // 所选行只认用户亲手选中的那个版本；「全部版本」是默认范围，不固定到任何版本。
  const allSelected = scope === 'all';
  const current = items.find((item) => item.id === selectedId) ?? null;
  const skeleton = status === 'loading' || loading;
  const listReady = !skeleton && !failed;
  // 归档项目的写接口一律 400 project_archived：不再给「新建版本」入口。
  const canCreate = canVersion && project?.status !== 'archived';
  const empty = listReady && items.length === 0;
  // 已知项目没有版本：这次列表成功且为空；或上一次成功是空的、这次重拉失败——入口是跳转不是写，失败态下也不收走（失败提示照常给）。
  const knownEmpty = empty || (failed && lastSuccessEmpty);

  // 按钮：当前版本号，或默认范围的「全部版本」；没有版本时弱化的「暂无版本」；列表拿不到时弱化的失败文案（点开即重试）。
  let label = t.noVersions;
  let hint = t.noVersions;
  let muted = true;
  if (failed) {
    label = t.versionListFailed;
    hint = t.versionListFailed;
  } else if (allSelected && items.length > 0) {
    // 「全部版本」是默认范围：有版本可切时按钮就显示它（跟随最新，见 versionPreference.ts）。
    label = t.allVersions;
    hint = t.switchVersion;
    muted = false;
  } else if (current) {
    label = current.name;
    hint = t.switchVersion;
    muted = false;
  } else if (skeleton) {
    hint = t.versionLoading;
  }
  // 零版本且不能新建：下拉里什么都没有，按钮不可点。
  const disabled = empty && !canCreate;

  if (skeleton) {
    // 骨架态同样包一层 .version-selector：148 / 136 / 128px 的宽度覆盖写在它的后代选择器上，裸按钮会按通用宽度
    // （192 / 168 / 148px）渲染，列表到货时再收缩、跳宽；rootRef 也因此保持挂载。
    return (
      <div className="version-selector" ref={rootRef}>
        <Button
          className="select-shell select-shell--loading"
          htmlType="button"
          disabled
          title={t.versionLoading}
          aria-label={t.versionLoading}
        >
          <span className="project-current-name skeleton project-switcher-skeleton" />
          <span className="project-select-arrow" aria-hidden="true" />
        </Button>
      </div>
    );
  }

  const choose = (id: string) => {
    setCurrent(id);
    setOpen(false);
    triggerRef.current?.focus();
  };

  const chooseAll = () => {
    setAllVersions();
    setOpen(false);
    triggerRef.current?.focus();
  };

  const goVersions = () => {
    setOpen(false);
    navigate(projectPath(projectId, 'project-versions'));
  };

  return (
    <div className="version-selector" ref={rootRef}>
      <Button
        ref={triggerRef}
        className={`select-shell${open ? ' open' : ''}`}
        htmlType="button"
        title={hint}
        disabled={disabled}
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onClick={() => setOpen((value) => !value)}
      >
        <span className={`project-current-name${muted ? ' version-current-name--muted' : ''}`}>{label}</span>
        <span className="project-select-arrow" aria-hidden="true" />
      </Button>
      {open ? (
        <div className="project-dropdown" id={menuId} ref={panelRef}>
          <div className="project-options" role="group" aria-label={t.switchVersion}>
            {items.length > 0 ? (
              <div
                className={`project-option version-option${allSelected ? ' active' : ''}`}
                aria-current={allSelected ? 'true' : undefined}
                title={t.allVersions}
                onClick={chooseAll}
              >
                <span className="po-dot" aria-hidden="true" />
                <span className="project-option-name">{t.allVersions}</span>
              </div>
            ) : null}
            {items.map((item) => {
              const selected = item.id === selectedId;
              return (
                <div
                  key={item.id}
                  className={`project-option version-option${selected ? ' active' : ''}`}
                  aria-current={selected ? 'true' : undefined}
                  title={item.name}
                  onClick={() => choose(item.id)}
                >
                  <span className="po-dot" aria-hidden="true" />
                  <span className="project-option-name">{item.name}</span>
                  <Tag className={`status status--xs version-option-status version-option-status--${item.status}`} color={VERSION_STATUS_COLOR[item.status] ?? 'default'}>
                    {Object.prototype.hasOwnProperty.call(t.versionStatus, item.status) ? t.versionStatus[item.status] : item.status}
                  </Tag>
                </div>
              );
            })}
            {knownEmpty && canCreate ? (
              <Button className="project-option version-option version-option--action" htmlType="button" type="text" block onClick={goVersions}>
                <span className="version-option-plus" aria-hidden="true">
                  +
                </span>
                <span className="project-option-name">{t.newVersion}</span>
              </Button>
            ) : null}
            {failed ? <div className="dropdown-note">{t.versionListFailed}</div> : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}
