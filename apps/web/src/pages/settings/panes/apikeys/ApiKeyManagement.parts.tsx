/**
 * 令牌列表：一行一枚令牌的行卡（账号设置弹窗右栏约 550px 宽，不再用固定 1000px 最小宽的表格）。
 * 名称 + 状态占第一行；令牌前缀掩码与签发范围挂在副行；创建 / 过期 / 最近使用收进 meta 行。
 * 撤销是自己的密钥的固有动作，恒渲染。
 */
import { useTheme } from "../../../../host/ThemeProvider";
import { formatOperationTs } from "../../../security/OperationLogs.api";
import { apikeysCopy } from "./ApiKeyManagement.copy";
import { apikeyDisplayStatus } from "./ApiKeyManagement.types";
import type { ApikeyRecord, ApikeyStatus } from "./ApiKeyManagement.types";
import { Button, Tag } from "antd";

const STATUS_CLASS: Record<ApikeyStatus, string> = {
  active: "success",
  revoked: "default",
  expired: "danger",
};

const STATUS_COLOR: Record<ApikeyStatus, "success" | "default" | "error"> = {
  active: "success",
  revoked: "default",
  expired: "error",
};

export interface ApikeysListProps {
  keys: ApikeyRecord[];
  onRevoke: (record: ApikeyRecord) => void;
}

export function ApikeysList({ keys, onRevoke }: ApikeysListProps) {
  const { language, dateFormat } = useTheme();
  const copy = apikeysCopy(language);
  const now = Date.now();
  return (
    <ul className="apikeys-list">
      {keys.map((record) => {
        const status = apikeyDisplayStatus(record, now);
        const created = formatOperationTs(record.createdAt, dateFormat) || record.createdAt;
        const expires = formatOperationTs(record.expiresAt, dateFormat) || record.expiresAt;
        return (
          <li
            className="apikeys-item"
            key={record.id}
            data-apikey-id={record.id}
            data-status={status}
          >
            <div className="apikeys-item-main">
              <div className="apikeys-item-head">
                <span className="apikeys-item-name" title={record.name}>
                  {record.name}
                </span>
                <Tag
                  className={`status status--${STATUS_CLASS[status]}`}
                  color={STATUS_COLOR[status]}
                >
                  {copy.status[status]}
                </Tag>
              </div>
              <div className="apikeys-item-sub">
                <code className="apikeys-item-prefix" title={record.prefix}>
                  {record.prefix}
                </code>
                {record.scopes.length > 0 ? (
                  <span className="apikeys-item-scopes">
                    {record.scopes.map((scope) => (
                      <Tag key={scope} className="status no-circle" color="default">
                        {scope}
                      </Tag>
                    ))}
                  </span>
                ) : null}
              </div>
              <div className="apikeys-item-meta">
                <span>
                  {copy.meta.created} {created}
                </span>
                <span>
                  {copy.meta.expires} {expires}
                </span>
                <span>
                  {record.lastUsedAt
                    ? `${copy.meta.lastUsed} ${formatOperationTs(record.lastUsedAt, dateFormat) || record.lastUsedAt}`
                    : copy.never}
                </span>
              </div>
            </div>
            <div className="apikeys-item-ops">
              {/* 撤销即删除：行从列表里消失、令牌立刻失效。过期行同样给撤销，用来清掉它。 */}
              <Button
                htmlType="button"
                className="btn btn-sm btn-ghost apikeys-revoke"
                onClick={() => onRevoke(record)}
                type="text"
                size="small"
              >
                {copy.revoke}
              </Button>
            </div>
          </li>
        );
      })}
    </ul>
  );
}
