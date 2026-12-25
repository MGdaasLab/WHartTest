import { useCallback, useMemo, useState } from 'react';
import { App as AntdApp, Button, Popconfirm, Space, Tag } from 'antd';
import { PlusOutlined } from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import {
  AppPagination,
  DEFAULT_PAGE_SIZE,
  AppSearch,
  AppTable,
  EmptyData,
} from '../../components';
import { useHost } from '../../hooks/useHost';
import { usePluginModalMask } from '../../hooks/usePluginModalMask';
import { resolveError } from '../../api';
import type { ScaffoldTask } from '../../types';
import { TaskDialog, type TaskFormValues } from './components/TaskDialog';
import { useTasks } from './hooks/useTasks';
import { pickCopy } from '../../i18n';


const STATUS_TAGS: Record<
  ScaffoldTask['status'],
  { color: 'default' | 'warning' | 'success'; className: string }
> = {
  todo: { color: 'default', className: 'status status--default' },
  doing: { color: 'warning', className: 'status status--warning' },
  done: { color: 'success', className: 'status status--success' },
};

export function ScaffoldExamplePage() {
  const host = useHost();
  const { message } = AntdApp.useApp();
  const t = pickCopy(host.lang, COPY);
  const tasks = useTasks(host.ready && host.surface === 'page');

  const [keyword, setKeyword] = useState('');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingTask, setEditingTask] = useState<ScaffoldTask | null>(null);
  const [saving, setSaving] = useState(false);

  // Report antd Modal state for fullscreen lift; the regular modal scrim stays inside this iframe.
  usePluginModalMask(host.ready && host.surface === 'page');

  const filteredTasks = useMemo(() => {
    const normalizedKeyword = keyword.trim().toLowerCase();
    if (!normalizedKeyword) return tasks.tasks;
    return tasks.tasks.filter((task) => (
      task.title.toLowerCase().includes(normalizedKeyword)
      || task.owner.toLowerCase().includes(normalizedKeyword)
    ));
  }, [keyword, tasks.tasks]);

  const pagedTasks = useMemo(() => (
    filteredTasks.slice((page - 1) * pageSize, page * pageSize)
  ), [filteredTasks, page, pageSize]);

  const openCreate = () => {
    setEditingTask(null);
    setDialogOpen(true);
  };

  const openEdit = (task: ScaffoldTask) => {
    setEditingTask(task);
    setDialogOpen(true);
  };

  const closeDialog = () => {
    setDialogOpen(false);
    setEditingTask(null);
  };

  const saveTask = useCallback(async (values: TaskFormValues) => {
    setSaving(true);
    try {
      if (editingTask) await tasks.updateTask(editingTask.id, values);
      else await tasks.createTask(values);
      message.success(t.saved);
      closeDialog();
    } catch (saveError) {
      message.error(resolveError(saveError, t.saveFailed));
    } finally {
      setSaving(false);
    }
  }, [editingTask, message, t, tasks]);

  const removeTask = useCallback(async (id: string) => {
    try {
      await tasks.deleteTask(id);
      message.success(t.deleted);
    } catch (deleteError) {
      message.error(resolveError(deleteError, t.deleteFailed));
    }
  }, [message, t, tasks]);

  const columns: ColumnsType<ScaffoldTask> = [
    { dataIndex: 'title', title: t.columnTitle, ellipsis: true },
    { dataIndex: 'owner', title: t.columnOwner, width: 140 },
    {
      dataIndex: 'status',
      title: t.columnStatus,
      width: 110,
      render: (value: ScaffoldTask['status']) => (
        <Tag color={STATUS_TAGS[value].color} className={STATUS_TAGS[value].className}>
          {t.statusLabels[value]}
        </Tag>
      ),
    },
    { dataIndex: 'updatedAt', title: t.columnUpdated, width: 170 },
    {
      key: 'actions',
      title: t.columnActions,
      width: 120,
      render: (_, task) => (
        <Space size={4}>
          <Button type="text" disabled={!host.canWrite} onClick={() => openEdit(task)}>
            {t.edit}
          </Button>
          <Popconfirm
            title={t.deleteConfirm}
            onConfirm={() => void removeTask(task.id)}
            okText={t.confirm}
            cancelText={t.cancel}
            disabled={!host.canWrite}
          >
            <Button type="text" danger disabled={!host.canWrite}>
              {t.delete}
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <div className="scaffold-page">
      <h1 className="page-title">{t.title}</h1>
      <div className="scaffold-header">
        <div className="scaffold-actions">
          <Button type="primary" icon={<PlusOutlined />} disabled={!host.canWrite} onClick={openCreate}>
            {t.create}
          </Button>
        </div>
      </div>

      {host.scopePref === 'all' && host.versionId ? (
        <div className="scaffold-scope">
          {t.allVersions.replace('{version}', host.versionName || host.versionId)}
        </div>
      ) : null}

      <div className="scaffold-body">
        <div className="scaffold-toolbar search-toolbar">
          <div className="search-box">
            <AppSearch
              value={keyword}
              onChange={(event) => {
                setKeyword(event.target.value);
                setPage(1);
              }}
              onSearch={(value) => {
                setKeyword(value);
                setPage(1);
              }}
              placeholder={t.searchPlaceholder}
            />
          </div>
          {tasks.source === 'demo' ? t.demoMode : null}
        </div>

        {tasks.error ? <div className="ant-form-item-extra">{tasks.error}</div> : null}

        <div className="scaffold-table-area">
          {filteredTasks.length === 0 && !tasks.loading ? (
            <EmptyData title={t.emptyTitle} description={t.emptyDescription} />
          ) : (
            <>
              <div className="scaffold-table-scroll">
                <AppTable
                  rowKey="id"
                  loading={tasks.loading}
                  columns={columns}
                  dataSource={pagedTasks}
                  rowClassName={() => 'scaffold-row'}
                />
              </div>
              <AppPagination
                className="scaffold-pagination"
                current={page}
                pageSize={pageSize}
                total={filteredTasks.length}
                showSizeChanger
                showQuickJumper
                onChange={(nextPage, nextPageSize) => {
                  setPage(nextPage);
                  setPageSize(nextPageSize);
                }}
              />
            </>
          )}
        </div>
      </div>

      <TaskDialog
        open={dialogOpen}
        task={editingTask}
        lang={host.lang}
        canWrite={host.canWrite}
        busy={saving}
        onClose={closeDialog}
        onSubmit={(values) => void saveTask(values)}
      />
    </div>
  );
}

const COPY: Record<ReturnType<typeof useHost>['lang'], {
  title: string;
  create: string;
  searchPlaceholder: string;
  demoMode: string;
  allVersions: string;
  emptyTitle: string;
  emptyDescription: string;
  columnTitle: string;
  columnOwner: string;
  columnStatus: string;
  columnUpdated: string;
  columnActions: string;
  statusLabels: Record<ScaffoldTask['status'], string>;
  edit: string;
  delete: string;
  deleteConfirm: string;
  confirm: string;
  cancel: string;
  saved: string;
  saveFailed: string;
  deleted: string;
  deleteFailed: string;
}> = {
  zh: {
    title: '插件前端脚手架',
    create: '新建任务',
    searchPlaceholder: '搜索标题或负责人',
    demoMode: '示例模式：未接入 tasks/* 后端',
    allVersions: '当前范围：全部版本（{version}）',
    emptyTitle: '暂无任务',
    emptyDescription: '新建任务后即可看到基础表格和分页。',
    columnTitle: '标题',
    columnOwner: '负责人',
    columnStatus: '状态',
    columnUpdated: '更新时间',
    columnActions: '操作',
    statusLabels: {
      todo: '待处理',
      doing: '进行中',
      done: '已完成',
    },
    edit: '编辑',
    delete: '删除',
    deleteConfirm: '确认删除这条任务？',
    confirm: '删除',
    cancel: '取消',
    saved: '已保存',
    saveFailed: '保存失败',
    deleted: '已删除',
    deleteFailed: '删除失败',
  },
  en: {
    title: 'Plugin frontend scaffold',
    create: 'Create task',
    searchPlaceholder: 'Search title or owner',
    demoMode: 'Demo mode: tasks/* backend is not connected',
    allVersions: 'Scope: all versions ({version})',
    emptyTitle: 'No tasks',
    emptyDescription: 'Create a task to see the table and pagination.',
    columnTitle: 'Title',
    columnOwner: 'Owner',
    columnStatus: 'Status',
    columnUpdated: 'Updated',
    columnActions: 'Actions',
    statusLabels: {
      todo: 'To do',
      doing: 'Doing',
      done: 'Done',
    },
    edit: 'Edit',
    delete: 'Delete',
    deleteConfirm: 'Delete this task?',
    confirm: 'Delete',
    cancel: 'Cancel',
    saved: 'Saved',
    saveFailed: 'Save failed',
    deleted: 'Deleted',
    deleteFailed: 'Delete failed',
  },
};
