/**
 * API 密钥（账号设置弹窗 →「API 密钥」分区，原 /app/settings/apikeys 页面，深链落点见 PersonalSettingsEntry）：
 * 用户自己签发带范围的平台令牌，用 Bearer 方式访问平台与项目接口。
 *
 * - 列表 + 新建弹窗（表单 → 「令牌只显示这一次」态）+ 撤销确认；没有编辑——令牌的范围与有效期签发后不可改，
 *   要换就撤销重建。也没有单独的删除：撤销即删除（同 GitLab 令牌），行从列表里消失、令牌立刻失效。
 *   明文只在新建成功的响应里出现一次，只存在弹窗里，关闭即清空。
 * - API Key 是个人凭据（只看 / 只管自己创建的），登录即可，新建 / 撤销不再按能力位显隐；
 *   签发范围仍由服务端按创建者自身权限封顶。
 * - 弹窗内的失败显示在弹窗内；弹窗关闭后的成功提示走分区自己的 Toast。
 * - 「新建」按钮经 actionsHost 渲染到账号设置弹窗底部（与保存 / 恢复默认同款动作位）。
 */
import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { Slot, ToastHost, useTheme, useToasts } from '../../../../host';
import { describeApikeyError, apikeyApi } from './ApiKeyManagement.api';
import { apikeysCopy } from './ApiKeyManagement.copy';
import { ApikeysList } from './ApiKeyManagement.parts';
import { ApikeysEmpty, ApikeysError, ApikeysSkeleton } from './ApiKeyManagement.states';
import type { ApikeyCreated, ApikeyRecord } from './ApiKeyManagement.types';
import { ApiKeyCreateDialog, ApiKeyRevokeDialog } from './ApiKeyDialogs';
import './ApiKeyManagementPane.css';
import { Button } from 'antd';
import { KeyRound } from 'lucide-react';


export interface ApiKeyManagementPaneProps {
  /** 账号设置弹窗底部的动作位：「新建 API 密钥」经 portal 渲染到这里；没有宿主时按钮内联在分区头部。 */
  actionsHost?: HTMLElement | null;
}

export function ApiKeyManagementPane({ actionsHost }: ApiKeyManagementPaneProps) {
  const { language } = useTheme();
  const copy = apikeysCopy(language);
  const { toast, toasts } = useToasts();

  const [keys, setKeys] = useState<ApikeyRecord[] | null>(null);
  const [failure, setFailure] = useState<unknown>(null);
  const [tick, setTick] = useState(0);
  const [createOpen, setCreateOpen] = useState(false);
  const [revoking, setRevoking] = useState<ApikeyRecord | null>(null);

  const reload = useCallback(() => setTick((value) => value + 1), []);

  // 挂载与每次写操作之后拉列表；写操作后的重拉不清空旧行，列表不闪骨架。失败则清空数据，回到错误态。
  useEffect(() => {
    let alive = true;
    setFailure(null);
    apikeyApi
      .list()
      .then((items) => {
        if (alive) setKeys(items);
      })
      .catch((err: unknown) => {
        if (alive) {
          setFailure(err);
          setKeys(null);
        }
      });
    return () => {
      alive = false;
    };
  }, [tick]);

  const loading = keys === null && failure === null;
  const openCreate = () => setCreateOpen(true);

  /** 签发成功：列表立刻补上新行并提示；弹窗留在已签发态，由用户看完明文后自己关闭。 */
  const onCreated = (created: ApikeyCreated) => {
    reload();
    toast(copy.created(created.record.name));
  };

  const createButton = (
    <Button htmlType="button" onClick={openCreate} type="primary">
      <KeyRound size={15} /> {copy.create}
    </Button>
  );

  return (
    <div className="apikeys-page" data-page="settings-apikeys">
      {/* 「新建」经 portal 渲染到账号设置弹窗底部的动作位（与其他分区的保存 / 恢复默认同款）。 */}
      {actionsHost && createButton ? createPortal(createButton, actionsHost) : null}

      {failure ? (
        <ApikeysError
          message={describeApikeyError(failure, language)}
          onRetry={reload}
        />
      ) : null}
      {loading ? (
        <section className="panel apikeys-panel" role="status" aria-label={copy.loading}>
          <ApikeysSkeleton />
        </section>
      ) : null}
      {keys && keys.length === 0 ? (
        <section className="panel apikeys-panel">
          <ApikeysEmpty onCreate={openCreate} />
        </section>
      ) : null}
      {keys && keys.length > 0 ? (
        <section className="panel apikeys-panel" aria-label={copy.listAria}>
          <ApikeysList keys={keys} onRevoke={setRevoking} />
        </section>
      ) : null}

      <Slot id="settings.section" contextData={{ scope: 'apikeys' }} />

      {/* 一直挂载、用 open 切换：关闭时 AppDialog 才能把焦点还给触发按钮。 */}
      <ApiKeyCreateDialog open={createOpen} onClose={() => setCreateOpen(false)} onCreated={onCreated} />
      <ApiKeyRevokeDialog
        open={revoking !== null}
        record={revoking}
        onClose={() => setRevoking(null)}
        onConfirm={async (record) => {
          await apikeyApi.revoke(record.id);
          toast(copy.revoked(record.name));
          reload();
        }}
      />
      <ToastHost items={toasts} />
    </div>
  );
}
