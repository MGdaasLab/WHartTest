import { Button, Tag, Typography } from 'antd';
import { useHost } from '../../../../hooks/useHost';
import { AppDrawer } from '../../../../components/drawer';
import { copyLabel, strVal, type IssueRow } from './checks';

interface Props {
  issue: IssueRow | null;
  onClose: () => void;
}

function severityTag(issue: IssueRow, t: ReturnType<typeof useHost>['t']) {
  const sev = strVal(issue.severity);
  const color = sev === 'high' ? 'error' : sev === 'medium' ? 'warning' : 'default';
  return <Tag color={color}>{copyLabel(t.severityLabels, sev)}</Tag>;
}

/**
 * Review issue detail drawer (read-only): code / title / severity / location / owner /
 * check item / description / suggestion, with a plain close action in the footer.
 */
export function IssueDetailDrawer({ issue, onClose }: Props) {
  const host = useHost();
  const copy = host.t;

  const body = issue ? (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12 }}>
        <div style={{ minWidth: 0 }}>
          <Typography.Text type="secondary" style={{ fontFamily: 'var(--font-mono, monospace)', fontSize: 12 }}>
            {strVal(issue.code)}
          </Typography.Text>
          <div style={{ fontSize: 16, fontWeight: 600, marginTop: 2 }}>{strVal(issue.title)}</div>
        </div>
        {severityTag(issue, copy)}
      </div>

      <div style={{ display: 'flex', flexDirection: 'column', gap: 8, fontSize: 13 }}>
        <div>
          <Typography.Text type="secondary">{copy.lblLocation}</Typography.Text>
          <div style={{ wordBreak: 'break-all' }}>{strVal(issue.location) || '-'}</div>
        </div>
        <div style={{ display: 'flex', gap: 24 }}>
          <div>
            <Typography.Text type="secondary">{copy.colOwner}</Typography.Text>
            <div>{strVal(issue.owner) || '-'}</div>
          </div>
          <div>
            <Typography.Text type="secondary">{copy.lblCheckItem}</Typography.Text>
            <div>{strVal(issue.checkItem) || '-'}</div>
          </div>
        </div>
      </div>

      <section
        style={{ border: '1px solid var(--border)', borderRadius: 8, padding: '10px 12px' }}
      >
        <Typography.Text strong>{copy.lblIssueDesc}</Typography.Text>
        <p style={{ whiteSpace: 'pre-wrap', margin: '6px 0 0' }}>{strVal(issue.description) || '-'}</p>
      </section>
      <section
        style={{ border: '1px solid var(--border)', borderRadius: 8, padding: '10px 12px' }}
      >
        <Typography.Text strong>{copy.lblIssueSuggest}</Typography.Text>
        <p style={{ whiteSpace: 'pre-wrap', margin: '6px 0 0' }}>{strVal(issue.suggestion) || '-'}</p>
      </section>
    </div>
  ) : null;

  return (
    <AppDrawer
      open={Boolean(issue)}
      onClose={onClose}
      size={560}
      title={copy.issueDetail}
      footer={(
        <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
          <Button onClick={onClose}>{copy.close}</Button>
        </div>
      )}
      destroyOnHidden
    >
      {body}
    </AppDrawer>
  );
}
