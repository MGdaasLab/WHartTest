# AntDesign 前端规范（AI 执行版）

> 本文件是指令，不是说明文。每条规则必须按原文执行，不得自由发挥。
> Token 唯一事实源：`apps/web/src/styles/_theme.scss`；antd 运行主题：`apps/web/src/theme/theme.json`。

## 0. 优先级（冲突时从高到低）

1. §9 防回退规则
2. §1 硬性禁止条款
3. §6 模块覆盖规则
4. `_theme.scss` 语义 Token
5. antd 默认行为

## 1. 硬性禁止（NEVER，出现即违规）

1. 禁止使用原生 `button` / `input` / `select` / `table` / `dialog` 标签；必须使用 antd 组件或 `components/` 封装。
2. 禁止硬编码颜色值（hex / rgb / rgba）；必须引用 `_theme.scss` 语义 Token。
3. 禁止修改或重定义全局 `--fs-*` / `--lh-*` / `--text-*`；禁止新建平行 Token。
4. 禁止业务按钮与输入框 / 下拉框 / 日期框等表单控件使用自定义尺寸；必须用默认尺寸。`size="small"` 仅限业务明确要求的特殊场景，并须在交付说明列出位置与原因。
5. 禁止使用静态 `message.*` 与静态确认弹窗；必须经 `Toast` / `AntdApp.useApp()`。
6. 禁止在业务页重复封装 `components/` 已有的同能力组件，禁止重复声明 antd Props。
7. 禁止另写空状态；必须复用 `EmptyData`。
8. 禁止旧 Token 名望文生义；必须按 §3.3 映射替换。
9. 禁止改 `theme.json` 中 antd 原色值来表达业务需求；业务颜色必须走 Token。
10. 禁止业务代码直接使用 antd `Modal`、`Modal.confirm`、原生 `dialog` 或自拼浮层；所有模态弹框（含插件前端）必须使用 `AppDialog`。仅 `AppDialog` 封装实现内部允许基于 antd `Modal`。
11. 新增 / 编辑等写操作表单必须用 `AppForm` + `AppFormItem`；`Form.useForm` 可直接使用，禁止直接用 antd `Form` / `Form.Item`、原生 `form` 或 `useState` 手拼受控表单。

## 2. 组件选型决策表

| 场景 | 必须使用 | 禁止 |
|---|---|---|
| 所有模态弹框（含插件前端） | `AppDialog` | antd `Modal`、`Modal.confirm`、原生 `dialog`、自拼浮层 |
| 详情查看 | `AppDrawer` | 弹框、跳页 |
| 空数据 | `EmptyData` | 自拼 SVG / 文字 |
| 表格 | `AppTable` | 原生 table、直接 antd Table |
| 带搜索表格页 | `.search-toolbar` + `AppTable` + `AppPagination` | 自拼搜索 / 表格 / 分页布局 |
| 表格可点击纯文本 | antd `Typography.Link` | `span` + `onClick`、普通正文色自绘 |
| 搜索框 | `AppSearch` | 原生 input 组合 |
| 表单 | `AppForm` + `AppFormItem` | antd `Form` / `Form.Item`、原生 `form`、`useState` 手拼表单 |
| 树 | `AppTree` | 原生 tree |
| 上传 | `AppUpload` | 原生 file input |
| 分页 | `AppPagination` | 自写分页 |
| 菜单 | `AppMenu` | 原生 list 拼菜单 |
| 标签 / 状态标签 | antd `Tag` + 全局 `.status` | 自绘 `span`、手写圆点 |
| 页签（Tab） | `Segmented`；抽屉内用 antd `Tabs` | 抽屉外的 antd `Tabs`、自拼按钮组 |
| 图标 | `AppIcon`（lucide-react / @tabler/icons-react） | antd icon 直接用、emoji |
| 图表 | Ant Design Charts | 其他图表库 |
| 消息反馈 | `Toast` / `AntdApp.useApp()` | 静态 `message.*` |

规则：业务与插件代码一律从 `components/`（经 `index.ts` 导出）取组件；`components/` 没有的用 antd 原组件；存在封装时禁止用原生标签。

规则：所有模态弹框（含插件前端）必须用 `AppDialog`；业务代码不直接用 antd `Modal` / `Modal.confirm`，也不用原生 `dialog` / 自拼浮层。构造与示例见 §2.7。

规则：新增 / 编辑等写操作表单必须用 `AppForm` + `AppFormItem`；`Form.useForm` 可直接使用，禁止直接用 antd `Form` / `Form.Item`、原生 `form` 或 `useState` 手拼受控表单。示例见 §2.7。

规则：搜索框必须使用 `AppSearch`；搜索图标由 `AppSearch` 内置，业务代码不得再手写 `prefix`。构造与示例见 §2.2（基准：用户管理）。

规则：输入框 / 下拉框 / 日期框等表单控件统一默认尺寸，新代码不写 `size`；仅业务明确要求的特殊场景可显式写 `size`，禁止用 CSS 变相缩小。示例见 §2.3。

规则：标签与状态标签用 antd `Tag`（`components/` 无封装），并叠用全局 `.status`；状态点由全局样式提供，带点不加 `no-circle`，不带点必须加 `no-circle`。构造与示例见 §2.4（基准：用户管理）。

规则：树必须用 `AppTree` + `className="app-tree"`；选中样式由 `.app-tree` 全局契约承载，业务代码只维护受控 `selectedKeys`，禁止另写选中背景、选中文字或自绘选中态。节点操作按钮必须收敛为竖向三点更多菜单。构造与示例见 §2.5（基准：测试用例 / 接口插件）。

规则：需要 Tab 的场景一律用 antd `Segmented` 实现（`components/` 无封装，直接用 antd）；唯一例外是抽屉（`AppDrawer`）内页签用 antd `Tabs`，抽屉外禁止使用 antd `Tabs`。构造与示例见 §2.1（基准：项目管理）。

规则：表格中除操作栏外，纯文本且可点击的内容列必须用 antd `Typography.Link`；文本颜色保持主题色，禁止保留普通正文色或用 `span` 自绘点击文本。示例见 §4.2。

规则：带搜索筛选的表格页用公共 `.search-toolbar` 样式，页面主体按「上方搜索、中间表格、下方分页」三段布局。构造与示例见 §4.3（基准：用户管理）。

### 2.1 Segmented 作页签（Tab）示例（基准：项目管理）

> 基准实现：`apps/web/src/pages/projects/ProjectsPage.parts.tsx`（项目管理列表页工具栏）。`components/` 无 Segmented 封装，直接用 antd `Segmented`；类型与值分开导入。

1. 受控用法：`value` + `onChange`，值类型显式泛型（如 `Segmented<'all' | 'active' | 'archived'>`）。
2. 必须写 `aria-label`；选项值是稳定英文 key，展示文案走 `Record<Language, …>` 双语表。
3. 选项统一由常量顺序数组 `map` 生成 `{ value, label }`，禁止在 JSX 里散写选项。
4. `label` 内可带附加信息（计数角标等），用独立 `span` + 模块通用类名；切换逻辑只放 `onChange`。

示例（节选项目管理列表页模式）：

```tsx
import { Segmented } from 'antd';

type StatusFilter = 'all' | 'active' | 'archived';
const FILTER_ORDER: StatusFilter[] = ['all', 'active', 'archived'];

const countFor = (value: StatusFilter): number | null => {
  if (!summary) return null;
  if (value === 'all') return summary.totalProjects;
  if (value === 'active') return summary.activeProjects;
  return summary.archivedProjects;
};

<Segmented<StatusFilter>
  className="projects-segmented"
  aria-label={copy.statusFilterAria}
  value={status}
  options={FILTER_ORDER.map((value) => {
    const count = countFor(value);
    return {
      value,
      label: (
        <>
          <span>{copy.filterLabels[value]}</span>
          {count !== null ? <span className="projects-seg-cnt">{count}</span> : null}
        </>
      ),
    };
  })}
  onChange={onStatusChange}
/>
```

抽屉例外：抽屉（`AppDrawer`）内页签用 antd `Tabs`；项目管理抽屉的 `Segmented` 页签条（`prj-dialog-tabs`）为存量实现，新代码不得复制。

### 2.2 搜索图标输入框示例（基准：用户管理）

> 基准数据流：`apps/web/src/pages/settings/panes/users/UserManagementPane.tsx`。搜索框组件必须用 `components/` 的 `AppSearch`；用户管理当前的 `Input + prefix={<Search />}` 是存量实现，新代码不得复制。

1. 从 `components/` 导入 `AppSearch`；搜索图标已内置，禁止手动声明 `prefix={<Search />}`。
2. 受控用法：`value` + `onChange`；`onChange` 直接接收输入框事件，由调用方更新统一筛选状态。
3. `placeholder` 与 `aria-label` 用双语表字段，两者语义不同时分开定义（如“搜索姓名或邮箱”与“搜索成员”）。
4. 需要原生搜索语义时写 `type="search"`；不要用 antd `Input.Search`。

示例（按用户管理的数据流改用标准组件）：

```tsx
import { AppSearch } from '../../../../components';

<AppSearch
  type="search"
  value={filters.keyword}
  placeholder={copy.searchPlaceholder}
  aria-label={copy.searchAria}
  onChange={(event) => directory.setKeyword(event.target.value)}
/>
```


### 2.3 表单控件默认尺寸

1. `Input` / `Select` / `DatePicker` / `RangePicker` / `AppSearch` 等表单控件默认使用 antd 默认档（middle），新代码不写 `size`。
2. 工具栏、筛选区、表单和弹窗内都先按默认尺寸；只有业务明确要求紧凑或特殊密度时才允许显式 `size="small"`，并说明该业务原因。
3. 禁止用 CSS 修改控件高度 / padding 来绕过默认尺寸。

✅ 正确：

```tsx
<Input value={keyword} onChange={(event) => setKeyword(event.target.value)} />
<Select value={role} onChange={setRole} options={roleOptions} />
<DatePicker value={date} onChange={setDate} />
<AppSearch value={keyword} onChange={(event) => setKeyword(event.target.value)} />
```

❌ 错误（无业务特殊要求时）：

```tsx
<Input size="small" />
<Select size="small" />
<DatePicker size="small" />
```


### 2.4 标签 / 状态标签示例（基准：用户管理）

> 基准实现：`apps/web/src/pages/settings/panes/users/UserTable.tsx` 的「角色」与「状态」列。`components/` 无 Tag 封装，直接用 antd `Tag`。

1. 标签一律用 antd `Tag`，并叠用全局 `.status`；禁止自绘 `span`、圆点 `span` 或另写标签样式。
2. 带状态点的标签只写 `.status` + 语义修饰类（如 `status--success` / `status--default`）；圆点由全局 `.status::before` 提供。
3. 角色等普通分类标签加 `no-circle` 隐藏状态点，用 `.status no-circle` + `color="default"`。
4. `color` 与语义修饰类保持一致（如 `status--success` 配 `color="success"`）；文案走 `Record<Language, …>` 双语表。

示例（节选用户管理表格列模式）：

```tsx
import { Tag } from 'antd';

// 带状态点：启用 / 停用等状态语义。
<Tag color="success" className="status status--success">{copy.statusActive}</Tag>
<Tag color="default" className="status status--default">{copy.statusDisabled}</Tag>

// 不带状态点：角色、普通分类。
<Tag color="default" className="status no-circle">{user.roleLabel || user.role}</Tag>
```


### 2.5 树选中与节点操作样式示例（基准：测试用例 / 接口插件）

> 基准实现：`bundled-plugins/test-cases/frontend/src/pages/test-cases/components/CaseTree.tsx` 与 `bundled-plugins/test-cases/frontend/src/_ant.scss`。

> 节点操作基准实现：`bundled-plugins/api-testing/frontend/src/pages/api-testing/ApiTab.tsx` 与 `bundled-plugins/api-testing/frontend/src/styles/api-testing.css`。存量 `type="text"` 不复制；新代码用 `variant="text"` + `color="default"`。

1. 树必须用 `AppTree`，根类名保持 `app-tree`；选中底色与选中文字由这个类统一渲染。
2. 默认单选：`multiple={false}`；`selectedKeys` 受控且只放当前高亮的 1 个 key，禁止把父组和子节点同时塞进选中集。
3. `selectedKeys` 从当前列表筛选结果派生：叶用例选中 `req:<id>`，分组筛选命中时选中分组 key；原节点消失时回落到“全部用例”或明确空数组，不残留高亮。
4. 点击回调读取 `info.node.key`，不要依赖 antd 反推后的 `keys`；重复点击已选中分组不得清空当前筛选。
5. 禁止在业务树节点里自绘选中背景 / 选中色 / 左侧条。
6. 树形下拉（`TreeSelect`）里只负责展开的行（`selectable: false` 的文档 / 模块 / 父目录）不是禁用项：不得置灰、不得用 `not-allowed` 光标，悬停底色与可选行相同。该样式只由 `_ant.scss` 的共享规则承担（宿主、各插件、脚手架与 create-plugin 模板同款，由 `apps/web/tests/treeSelectExpandOnlyRows.test.ts` 逐份守护），业务样式不另写、不改回。

示例（测试用例树的单选 key 模式）：

```tsx
import { AppTree } from '../../../components';
import { type TreeProps } from 'antd';

type CaseTreeKey = '__all__' | 'doc:login' | 'mod:login:auth' | 'req:tc-001';

const selectedKeys: CaseTreeKey[] = activeCaseId
  ? [`req:${activeCaseId}` as CaseTreeKey]
  : ['__all__'];

const handleSelect: TreeProps['onSelect'] = (_keys, info) => {
  const key = String(info.node.key) as CaseTreeKey;
  if (key === '__all__') return clearCaseFilter();
  if (key.startsWith('req:')) return selectCase(key.slice(4));
  selectCaseGroup(key);
};

<AppTree
  className="app-tree"
  treeData={caseTreeData}
  multiple={false}
  selectedKeys={selectedKeys}
  expandedKeys={expandedKeys}
  onExpand={handleExpand}
  onSelect={handleSelect}
/>
```

选中样式（全局 `.app-tree`，不在页面里重复写）：

```scss
.app-tree {
  .ant-tree-treenode.ant-tree-treenode-selected,
  .ant-tree-treenode.ant-tree-treenode-selected:hover,
  .ant-tree-treenode.ant-tree-treenode-selected:focus-within {
    background: var(--accent-soft);
  }

  .ant-tree-node-content-wrapper.ant-tree-node-selected {
    background: transparent;
    color: var(--accent-ink);
    font-weight: 500;
  }
}
```


#### 树节点操作按钮（竖向三点，基准：接口插件）

1. 树节点内出现操作按钮时，一律收敛为一个竖向三点更多入口；禁止在节点行内平铺多个图标按钮、文本按钮或自绘按钮组。
2. 更多入口用 antd `Dropdown`（`trigger={['click']}`）+ antd `Button`（`variant="text"` + `color="default"`）+ `AppIcon icon={EllipsisVertical} size={14}`；按钮必须有 `title` 和 `aria-label`。
3. 菜单项图标用 `AppIcon` 承接 lucide 图标，尺寸 `14`；危险操作标 `danger: true`；菜单点击与触发器点击都要 `stopPropagation()`，避免触发树节点选中。
4. 节点行保持单行：名称可截断并撑满剩余宽度，操作组固定在右侧、不参与截断。

示例（接口插件按钮组模式，类名抽成通用结构）：

```tsx
import { Button, Dropdown, type MenuProps } from 'antd';
import { EllipsisVertical, FolderPlus, Pencil, Trash2 } from 'lucide-react';
import { AppIcon } from '../../../components';

const actionItems: NonNullable<MenuProps['items']> = [
  { key: 'add', label: copy.add, icon: <AppIcon icon={FolderPlus} size={14} /> },
  { key: 'rename', label: copy.rename, icon: <AppIcon icon={Pencil} size={14} /> },
  { key: 'delete', label: copy.delete, icon: <AppIcon icon={Trash2} size={14} />, danger: true },
];

const renderTreeMore = (label: string, items: NonNullable<MenuProps['items']>, onPick: (key: string) => void) => (
  <Dropdown
    trigger={['click']}
    menu={{
      items,
      onClick: ({ key, domEvent }) => {
        domEvent.stopPropagation();
        onPick(String(key));
      },
    }}
  >
    <Button
      variant="text"
      color="default"
      className="app-tree-action"
      icon={<AppIcon icon={EllipsisVertical} size={14} />}
      title={label}
      aria-label={`${copy.moreActions}: ${label}`}
      onClick={(event) => event.stopPropagation()}
    />
  </Dropdown>
);

<span className="app-tree-row">
  <span className="app-tree-title" title={node.name}>
    {node.name}
  </span>
  <span className="app-tree-actions">
    {renderTreeMore(node.name, actionItems, (key) => onNodeAction(node.id, key))}
  </span>
</span>
```

对应布局与按钮尺寸：

```scss
.app-tree {
  .app-tree-row {
    display: flex;
    align-items: center;
    gap: 6px;
    min-width: 0;
    min-height: 28px;
  }

  .app-tree-title {
    flex: 1 1 auto;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .app-tree-actions {
    display: inline-flex;
    align-items: center;
    flex: none;
    margin-left: auto;
  }

  .ant-btn.app-tree-action {
    width: 16px;
    min-width: 16px;
    height: 26px;
    padding: 0;
  }
}
```

### 2.6 EmptyData 父级上下居中

1. `EmptyData` 是空态内容，不是定位容器；父级负责撑起可用高度并控制上下位置。
2. 页面剩余区域用 `flex: 1 1 auto` + `min-height: 0`；固定区域用明确 `height` / `min-height`。
3. 父级用 flex 居中：`display: flex; align-items: center; justify-content: center;`。
4. 嵌入面板 / 表格 / 卡片时用 `variant="plain"`；禁止用固定 `padding-top`、`margin-top`、`position: absolute` 或自绘空态摆放。

示例（空态占满父级剩余高度，并上下居中）：

```tsx
<section className="panel">
  <div className="empty-host">
    <EmptyData
      variant="plain"
      title={copy.emptyTitle}
      description={copy.emptyDesc}
    />
  </div>
</section>
```

```scss
.panel {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
}

.empty-host {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  align-items: center;      /* 上下居中 */
  justify-content: center;
}
```

### 2.7 AppDialog 唯一模态弹框组件

1. 业务与插件前端的所有模态弹框一律使用 `AppDialog`；禁止直接使用 antd `Modal`、`Modal.confirm`、原生 `dialog` 或自拼浮层。
2. 只有 `AppDialog` 封装实现内部允许基于 antd `Modal`；业务代码不得复用其内部实现，也不得新建第二个弹框基座。
3. 宿主页面默认使用 `apps/web/src/host/AppDialog.tsx`；插件前端在 iframe 内运行，必须使用本插件包内的 `components/AppDialog.tsx`（基准：`plugin-devkit/frontend-scaffold/src/components/AppDialog.tsx`），不得跨 iframe 引用宿主组件。
4. 改既有页面：按 §9 沿用当前已迁移的 `AppDialog` 入口；新代码一律按本节执行，不新增 antd `Modal` 直用或第二个弹框基座。
5. 新增 / 编辑内容必须用 `AppForm` + `AppFormItem` 组织；提交走 `AppForm` 的 `onFinish`（可用 footer 按钮 `form.submit()` 触发），禁止用 `useState` 逐字段手拼受控表单。其他新增 / 编辑场景同样执行。

示例（插件弹框，基准：`plugin-devkit/frontend-scaffold/src/pages/example/components/TaskDialog.tsx`）：

```tsx
import { Button, Form, Input } from 'antd';
import { AppDialog, AppForm, AppFormItem } from '../../../components';

const [form] = Form.useForm<TaskFormValues>();

<AppDialog
  open={open}
  onClose={onClose}
  title={task ? copy.editTitle : copy.createTitle}
  size="md"
  busy={busy}
  footer={(
    <>
      <Button data-autofocus onClick={onClose}>{copy.cancel}</Button>
      <Button type="primary" disabled={!canWrite || busy} onClick={() => form.submit()}>
        {copy.save}
      </Button>
    </>
  )}
>
  <AppForm form={form} onFinish={onSubmit}>
    <AppFormItem name="title" label={copy.titleLabel} rules={[{ required: true }]}>
      <Input />
    </AppFormItem>
  </AppForm>
</AppDialog>
```

## 3. 样式规则

### 3.1 字号阶梯（必须引用 Token）

| 层级 | 用途 | Token | size / line-height | font-weight |
|---|---|---|---|---|
| L1 页面主标题 | 每页唯一大标题 | `--fs-xl` / `--lh-xl` | 22 / 30 | 700 |
| L2 区块标题 | 卡片、弹窗、抽屉、面板标题 | `--fs-lg` / `--lh-lg` | 16 / 24 | 700 |
| L3 正文 | 表格内容、导航、按钮、输入框、表单标签、人名 | `--fs-md` / `--lh-md` | 14 / 22 | 400 常规；500 强调；600 选中 |
| L4 次要信息 | 页面描述、面包屑、邮箱、辅助说明 | `--fs-sm` / `--lh-sm` | 13 / 20 | 400–500 |
| L5 弱提示 | 表头、字段名、提示语、时间戳、分页信息、标签 | `--fs-xs` / `--lh-xs`（表头 13 / 20） | 12 / 18 | 400–500 |
| 占位符 | placeholder、禁用态、空状态 | — | 14 / 22（搜索框 13） | 400 |
| 角标徽章 | 特殊 | — | 10.5 / — | 600 |

全局字体栈必须消费 `var(--font-ui)`，禁止另行声明。

### 3.2 文字颜色（必须引用 Token）

| Token | 浅色 | 深色 | 语义 |
|---|---|---|---|
| `--text-1` | `#1D2129` | `#E9EAED` | 标题、表格主内容、导航、输入值 |
| `--text-2` | `#4E5969` | `#C2C6CD` | 常规正文、状态文本 |
| `--text-3` | `#444444` | `#D4D7DD` | 表格单元格文本 |
| `--text-4` | `#888888` | `#9AA0AB` | 页面描述、面包屑、次要信息 |
| `--text-5` | `#86909C` | `#8A909B` | 表头、字段标签、提示、分页信息 |
| `--text-ph` | `#A9AEB8` | `#6E7480` | 占位符、禁用态、最弱提示 |

状态 / 功能色只用于状态语义，不作正文色。品牌主色 `#00AAF7`（Hover `#00A0E9`，Active `#0090DC`），必须引用 `--btn-primary-*` / `--accent-*` 或对应语义 Token。

`--text-inverse` 是反色保留 Token，不参与 `--text-1..5/ph` 语义档。

### 3.3 存量别名映射（遇到旧名必须替换）

| 旧名 | 必须替换为 |
|---|---|
| `--text` | `--text-1` |
| `--text-secondary` | `--text-2` |
| `--text-tertiary` | `--text-4` |
| `--apple-text-primary` | `--text-1` |
| `--apple-text-secondary` | `--text-2` |
| `--apple-text-tertiary` | `--text-5` |
| `--apple-text-quaternary` | `--text-ph` |

### 3.4 正反示例

✅ 正确（引用 Token）：

```scss
.title {
  font-size: var(--fs-lg);
  line-height: var(--lh-lg);
  color: var(--text-1);
}
```

❌ 错误（硬编码 + 旧别名）：

```scss
.title {
  font-size: 16px;
  line-height: 24px;
  color: #1D2129;      // 禁止硬编码
  color: var(--text);  // 禁止旧 Token 名
}
```

✅ 正确（默认尺寸按钮 + 文本型按钮）：

```tsx
<Button type="primary">保存</Button>
<Button variant="text" color="default">取消</Button>
```

❌ 错误：

```tsx
<Button type="primary" size="large">保存</Button>
<Button type="primary" size="small">保存</Button>
```

## 4. 布局细则

1. 页面大标题：`h1`，`var(--fs-xl)`（22px），单独一行。
2. header 与 body 之间间距：10px。
3. 表格行内按钮 3 个以上（超过 3 个）：必须收纳为「三个点」更多按钮，点击下拉展开；构造与示例见 §4.1（基准：用户管理）。
4. 按钮图标：Lucide React；文本型按钮：`variant="text"` + `color="default"`。
5. class 名称必须使用通用可复用名，禁止一次性自定义名。
6. 样式复用顺序：`styles/common.scss` → `styles/ant.scss` → 模块私有样式（仅业务私有视觉，颜色一律 Token）。

### 4.1 表格行内操作与「三个点」更多（基准：用户管理）

> 基准实现：`apps/web/src/pages/settings/panes/users/UserTable.tsx` 操作列。该存量实现的行内按钮 `size="small"` / `color="primary"` 不复制进新代码；新代码一律默认尺寸 + `variant="text"` + `color="default"`（§1.4 / §4.4）。

1. 先构造 `actionItems`（`NonNullable<MenuProps['items']>`）：每项必须 `key` + `label` + `icon`（`AppIcon` 承接 lucide 图标，`size={14}`）+ `onClick`；危险操作（删除等）标 `danger: true`；条件禁用必须同时给 `title` 说明原因。
2. `actionItems.length > 3` 时必须收纳：antd `Dropdown`（`trigger={['click']}`；`components/` 无同能力封装，直接用 antd）内放文本型图标按钮，`icon={<AppIcon icon={Ellipsis} size={14} />}`，并写 `aria-label`（`操作列名：行标识`）。
3. 3 个及以下操作时直接渲染行内文本按钮（`variant="text"` + `color="default"`，默认尺寸）。
4. 无权限 / 无能力的操作不构造进 `actionItems`（按能力位显隐）；文案用 `Record<Language, …>` 成对维护 zh / en。

示例（节选用户管理操作列模式）：

```tsx
import { Button, Dropdown, type MenuProps } from 'antd';
import { AppIcon } from '../components';
import { Edit, Ellipsis, Power, Trash2 } from 'lucide-react';

const actionItems: NonNullable<MenuProps['items']> = [
  { key: 'edit', label: copy.edit, icon: <AppIcon icon={Edit} size={14} />, onClick: () => onEdit(row) },
  { key: 'toggle', label: copy.disable, icon: <AppIcon icon={Power} size={14} />, onClick: () => onToggle(row) },
  { key: 'delete', label: copy.delete, icon: <AppIcon icon={Trash2} size={14} />, danger: true, onClick: () => onDelete(row) },
];

// 3 个以上操作：收纳为「三个点」更多
{actionItems.length > 3 ? (
  <Dropdown menu={{ items: actionItems }} trigger={['click']}>
    <Button
      variant="text"
      color="default"
      aria-label={`${copy.actions}: ${row.name}`}
      icon={<AppIcon icon={Ellipsis} size={14} />}
    />
  </Dropdown>
) : (
  <Button variant="text" color="default" onClick={() => onEdit(row)}>{copy.edit}</Button>
)}
```

### 4.2 表格可点击纯文本（除操作栏）

1. 非操作栏列如果是纯文本且可点击，必须用 antd `Typography.Link` 承载 `onClick`。
2. 颜色保持 antd 主题链接色（对应 `--accent`，Hover 对应 `--accent-hover`）；禁止覆盖成普通正文色。
3. 禁止用普通 `span + onClick`、自绘链接样式或操作栏文本按钮模拟内容链接。
4. 该规则只管内容列；操作栏仍按 §4.1 使用文本型按钮或更多菜单。

示例（名称列纯文本可点击）：

```tsx
import { Typography } from 'antd';

{
  title: copy.colName,
  dataIndex: 'name',
  render: (_, row) => (
    <Typography.Link onClick={() => onOpenDetail(row)}>
      {row.name}
    </Typography.Link>
  ),
}
```

### 4.3 带搜索表格页三段布局（基准：用户管理）

> 基准实现：`apps/web/src/pages/settings/panes/users/UserManagementPane.tsx`；公共样式在 `apps/web/src/styles/_common.scss`。`.search-toolbar` / `.search-box` / `.actions` / `.page-panel` 是公共结构；下例中的 `table-scroll` 等类是模块类名，禁止跨页面复用 `ump-*`。

1. 带搜索 / 筛选的表格页用 `panel page-panel` 承载，并保持「上方搜索、中间表格、下方分页」三段。
2. 搜索区用 `.search-toolbar`：左侧 `.search-box` 放搜索框和筛选控件，右侧 `.actions` 放清筛选 / 主操作；禁止另写第二套工具栏布局。
3. 表格区占剩余高度：`flex: 1 1 auto` + `min-height: 0`；`AppTable` 保持 `pagination={false}`，表体滚动、表头固定。
4. 分页必须用 `AppPagination` / `AppTable` 内建分页承载，独立分页放底部；`AppPagination` 默认 `size="small"`，新代码不要重复写 `size`，禁止手写 `Select + Pagination` 组合。
5. 分页 size changer（ant-pagination-options）的每页条数选项全局统一为 `PAGE_SIZE_OPTIONS`（10 / 20 / 50 / 100 / 200），`AppPagination` 与 `AppTable` 内建分页已默认注入；不要自造第二套选项或另建局部 `pageSizeOptions` 常量。
6. 搜索框与筛选控件按 §2.2 / §2.3 使用默认尺寸；不要手写搜索图标 prefix。
7. 无分页或当前无数据时省略分页；表格区仍按剩余高度布局。

示例（按用户管理布局抽象为通用模块类）：

```tsx
import { Button, Select } from 'antd';
import { AppPagination, AppSearch, AppTable } from '../components';

<div className="panel page-panel">
  <div className="search-toolbar">
    <div className="search-box">
      <AppSearch
        className="input"
        type="search"
        value={filters.keyword}
        placeholder={copy.searchPlaceholder}
        aria-label={copy.searchAria}
        onChange={(event) => filters.setKeyword(event.target.value)}
      />
      <div className="select-wrap select-wrap--auto">
        <Select
          aria-label={copy.roleAria}
          value={filters.role}
          onChange={(value) => filters.setRole(value)}
          options={roleOptions}
        />
      </div>
    </div>
    <div className="actions">
      {filters.active ? (
        <Button type="primary" onClick={filters.reset}>
          {copy.clearFilters}
        </Button>
      ) : null}
    </div>
  </div>

  <div className="table-scroll">
    <AppTable<MemberRow>
      className="page-table"
      rowKey="id"
      columns={columns}
      dataSource={rows}
      loading={loading}
      pagination={false}
      scroll={{ x: 1180, y: '100%' }}
      tableLayout="fixed"
    />
  </div>

  {total > 0 ? (
    <AppPagination
      className="page-pagination"
      current={pageIndex}
      total={total}
      pageSize={pageSize}
      showSizeChanger={false}
      showTotal={(currentTotal, range) => copy.paginationTotal(range[0], range[1], currentTotal)}
      onChange={goToPage}
    />
  ) : null}
</div>
```

对应表格区与分页占位（只放模块类名内）：

```scss
.table-scroll {
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
}

.table-scroll .page-table {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
}

.table-scroll .page-table > .ant-spin,
.table-scroll .page-table > .ant-spin-nested-loading,
.table-scroll .page-table > .ant-spin > .ant-spin-container,
.table-scroll .page-table .ant-table,
.table-scroll .page-table .ant-table-container {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
}

.table-scroll .page-table .ant-table-header {
  flex: 0 0 auto;
}

.table-scroll .page-table .ant-table-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
}

.page-pagination {
  flex: 0 0 auto;
}
```

## 5. 类型与调用约定

必须分开导入值与类型：

```tsx
import { Table, type TableProps } from 'antd';
import { AppTable } from '../components';
```

表格 / 上传必须显式携带行泛型：

```tsx
interface Row {
  id: string;
  name: string;
}

const columns: TableProps<Row>['columns'] = [
  { dataIndex: 'name', title: '名称' },
];

<AppTable<Row> rowKey="id" columns={columns} dataSource={rows} />
```

`AppTable` 会统一处理未显式设置 `width` 的内容列：超过 450px 时使用 antd `ellipsis`；操作列必须显式设置列宽，或使用 action / operation 类列名以跳过文本截断。

消息反馈必须经 hook：

```tsx
const { message } = AntdApp.useApp();
```

## 6. 模块字号覆盖（2026-12-14 裁决，优先于 §3.1）

范围：项目概览、项目需求管理、项目语音、测试用例、接口测试、UI 自动化、项目配置、项目环境。

1. 上述模块业务字号（非 antd 组件标签内）：必须默认 14px，最小 13px；次要行高可用 20px / 22px。
2. 覆盖必须只在模块自身 CSS / 内联样式 / 局部作用域生效。
3. 禁止修改宿主 `_theme.scss` 全局值。

## 7. 文件结构约定

```text
apps/web/src/
├── host/
│   ├── AntdProvider.tsx     # locale、主题算法、ConfigProvider、AntdApp
│   ├── AppDialog.tsx        # 宿主弹窗入口
│   └── Toast.tsx            # message 统一封装
├── theme/
│   └── theme.json           # antd light/dark token 配置
├── styles/
│   ├── app.scss             # 样式入口 @use theme/ant/common
│   ├── _theme.scss          # CSS Token 唯一事实源（浅色 :root，深色 :root[data-theme="dark"]）
│   ├── _ant.scss            # antd 全局覆盖（组件覆盖集中在此）
│   └── _common.scss         # 宿主公共样式
└── components/              # 共享 antd 封装，经 index.ts 统一导出
    ├── dialog/ drawer/ empty/ form/ icon/ menu/
    ├── pagination/ search/ table/ tree/ upload/
    └── index.ts
```

版本事实：antd `^6.7.3`，@ant-design/icons `^6.3.4`。
运行链路：`App.tsx` → `ThemeProvider`（语言 / 明暗）→ `AntdProvider` → `CompositionProvider` → 业务路由。

## 8. 提交前自检清单

- [ ] 无原生 button / input / select / table / dialog 标签
- [ ] 无硬编码颜色，全部引用语义 Token
- [ ] 无旧 Token 名残留（§3.3 映射已替换）
- [ ] 按钮与表单控件全部默认尺寸；`small` 仅业务特殊要求且有说明；表格按钮 3 个以上已收纳更多菜单
- [ ] 带搜索表格页用 `.search-toolbar` + 三段布局：上搜索、中表格、下 AppPagination；表格区撑满剩余高度
- [ ] 表格非操作列可点击纯文本用 Typography.Link，颜色为主题色
- [ ] 树用 `AppTree` + `.app-tree`，选中态受控且不自绘；节点操作用竖向三点 Dropdown
- [ ] 树形下拉（`TreeSelect`）只展开的行不置灰、不用 `not-allowed`（共享规则在 `_ant.scss`，业务样式不另写）
- [ ] Tag / 状态标签用 antd `Tag` + 全局 `.status`；圆点由样式提供，不手写
- [ ] Tab 需求：抽屉内用 antd `Tabs`，其余一律 `Segmented`
- [ ] 所有模态弹框（含插件前端）用 `AppDialog`；业务代码不直接用 antd `Modal` / `Modal.confirm` / 原生 `dialog` / 自拼浮层；详情用 AppDrawer，空态用 EmptyData
- [ ] 新增 / 编辑等写操作表单用 `AppForm` + `AppFormItem`；不直接用 antd `Form` / `Form.Item` / 原生 `form` / `useState` 手拼表单
- [ ] EmptyData 父级撑起可用高度并上下居中；不用固定 padding / absolute
- [ ] 消息反馈走 Toast / useApp，无静态 message
- [ ] 未修改全局 `--fs-*` / `--lh-*` / `--text-*`
- [ ] 模块字号符合 §6（默认 14，最小 13）
- [ ] 类型与值分开导入；表格 / 上传带显式泛型
- [ ] 未回退既有迁移（Token 引用、封装组件、拆分结构完好，符合 §9）

## 9. 防回退规则（修改既有代码，最高优先级）

> 本节解决「AI 重新生成覆盖他人既有修改」。与其他任何指令冲突时，以本节为准。

1. 修改任何既有文件前，必须先完整读取该文件当前内容，禁止凭记忆或模板直接重写。
2. 只做与当前任务直接相关的最小修改；禁止整文件重写、禁止顺手重构、禁止删除与任务无关的代码。
3. 禁止回退既有代码中已完成的规范迁移，包括但不限于：
   - 已引用 `--text-*` / `--fs-*` 等 Token 的颜色与字号，改回硬编码；
   - 已使用 `AppDialog` / `AppDrawer` / `EmptyData` / `AppTable` 等封装，改回 antd 原组件或原生标签；
   - 已拆分的子组件、已抽离的工具函数，合并回单文件；
   - 他人已修复的样式、布局与交互。
4. 发现与规范不一致的既有代码：只修与当前任务直接相关的部分；无关违规顺带修复时，必须在交付说明中逐条列出，禁止静默重写。
5. 任务明确要求「重新实现 / 重写」时，必须先在交付说明中列出将被删除的既有实现清单，经确认后才可执行。
