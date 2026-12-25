/** 加载骨架、空态、错误态与二次确认弹窗。 */
import { useState } from 'react';
import { AppDialog } from '../../host/AppDialog';
import { useTheme } from '../../host/ThemeProvider';
import { describeError } from './ProjectsPage.api';
import { PROJECTS_COPY } from './ProjectsPage.i18n';
import { Card, Button } from 'antd';
import { EmptyData } from '../../components/empty';
import { FolderPlus } from 'lucide-react';


export function ProjectsSkeleton() {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  return (
    <div className="projects-skeleton" aria-busy="true" aria-label={copy.states.loadingList}>
      {[0, 1, 2].map((card) => (
        <Card className="projects-skeleton-card" key={card}>
          <div className="projects-skeleton-head">
            <span className="skeleton projects-skeleton-ic" />
            <div className="projects-skeleton-meta">
              <span className="skeleton projects-skeleton-name" />
              <span className="skeleton projects-skeleton-desc" />
            </div>
          </div>
          <span className="skeleton projects-skeleton-stats" />
          <div className="projects-skeleton-foot">
            <span className="skeleton projects-skeleton-chip" />
            <span className="skeleton projects-skeleton-chip" />
          </div>
        </Card>
      ))}
    </div>
  );
}

export function ProjectsError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  return (
    <div className="callout callout--danger projects-callout">
      <div>
        <b>{copy.states.loadFailedTitle}</b>
        <div className="projects-callout-text">{message}</div>
      </div>
      <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
        {copy.retry}
      </Button>
    </div>
  );
}

export function ProjectsEmpty({
  filtered,
  canCreate,
  onCreate,
  onReset,
}: {
  filtered: boolean;
  /** 空态里的「新建项目」按 project.create 显隐。 */
  canCreate: boolean;
  onCreate: () => void;
  onReset: () => void;
}) {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  return (
    <EmptyData
      variant="plain"
      title={filtered ? copy.states.emptyFilteredTitle : copy.states.emptyTitle}
      description={filtered ? copy.states.emptyFilteredDesc : copy.states.emptyDesc}
    >
      {filtered ? (
        <Button className="btn btn-sm" htmlType="button" onClick={onReset} size="small">
          {copy.states.clearFilters}
        </Button>
      ) : canCreate ? (
        <Button className="btn btn-primary btn-sm" htmlType="button" onClick={onCreate} type="primary" size="small">
          <FolderPlus size={15} /> {copy.createProject}
        </Button>
      ) : null}
    </EmptyData>
  );
}

export interface ConfirmSpec {
  title: string;
  description?: string;
  confirmLabel: string;
  danger?: boolean;
  run: () => Promise<void>;
}

export function ConfirmDialog({ spec, onClose }: { spec: ConfirmSpec; onClose: () => void }) {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await spec.run();
      onClose();
    } catch (err) {
      setError(describeError(err, language));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open
      onClose={onClose}
      title={spec.title}
      size="sm"
      busy={busy}
      footer={
        <>
          <Button
            className="btn"
            htmlType="button"
            onClick={onClose}
            disabled={busy}
            data-autofocus={spec.danger ? 'true' : undefined}
          >
            {copy.cancel}
          </Button>
          <Button
            className={`btn ${spec.danger ? 'btn-danger' : 'btn-primary'}`}
            htmlType="button"
            onClick={() => void submit()}
            disabled={busy}
           type="primary" danger>
            {busy ? copy.confirm.processing : spec.confirmLabel}
          </Button>
        </>
      }
    >
      {spec.description ? <p className="projects-confirm-text">{spec.description}</p> : null}
      {error ? <div className="callout callout--danger projects-callout-text">{error}</div> : null}
    </AppDialog>
  );
}
