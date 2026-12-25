import { Space, Tag, Typography } from 'antd';
import type { TestCase } from '../../../types';
import type { Copy } from '../../../i18n';
import { toCaseSteps } from '../utils/steps';

interface Props {
  item: TestCase;
  t: Copy;
}

function priorityColor(priority: string): string {
  if (priority === 'P0') return 'error';
  if (priority === 'P1') return 'warning';
  return 'processing';
}

/** Read-only case detail rendered in the review dialog; the reviewer sees every stored field. */
export function CaseDetail({ item, t }: Props) {
  const steps = toCaseSteps(item.steps);
  const tags = Array.isArray(item.tags) ? item.tags.map((tag) => String(tag)).filter(Boolean) : [];
  const requirements = item.requirements || [];
  const priority = String(item.priority || 'P1');

  return (
    <div className="tc-case-detail">
      <dl className="tc-case-detail-grid tc-case-detail-grid--basic">
        <div className="tc-case-detail-field">
          <dt className="tc-case-detail-label">{t.fieldModule}</dt>
          <dd className="tc-case-detail-value">{item.module || '—'}</dd>
        </div>
        <div className="tc-case-detail-field">
          <dt className="tc-case-detail-label">{t.fieldPriority}</dt>
          <dd className="tc-case-detail-value">
            <Tag color={priorityColor(priority)} style={{ fontWeight: 600, fontSize: 13, marginInlineEnd: 0 }}>
              {priority}
            </Tag>
          </dd>
        </div>
      </dl>

      <section className="tc-case-detail-section tc-case-detail-section--content">
        <h3 className="tc-case-detail-label">{t.fieldRequirements}</h3>
        {requirements.length ? (
          <Space size={[4, 4]} wrap>
            {requirements.map((requirement) => {
              const state = requirement.change?.state;
              const text = `${requirement.code ? `${requirement.code} ` : ''}${requirement.title}`;
              return (
                <Tag
                  key={requirement.id}
                  className={`tc-req-tag${state === 'deleted' ? ' tc-req-tag--deleted' : ''}`}
                  color={state === 'deleted' ? 'red' : state === 'changed' ? 'orange' : undefined}
                  title={text}
                >
                  {text}
                </Tag>
              );
            })}
          </Space>
        ) : (
          <div className="tc-case-detail-value">—</div>
        )}
      </section>

      <section className="tc-case-detail-section tc-case-detail-section--content">
        <h3 className="tc-case-detail-label">{t.fieldPreconditions}</h3>
        <div className="tc-case-detail-value">{item.preconditions || '—'}</div>
      </section>

      <section className="tc-case-detail-section tc-case-detail-section--steps">
        <h3 className="tc-case-detail-label">{t.fieldSteps}</h3>
        {steps.length ? (
          <ol className="tc-case-detail-steps">
            {steps.map((step, idx) => (
              <li key={idx} className="tc-case-detail-step">
                <span className="tc-step-num">{idx + 1}.</span>
                <div className="tc-case-detail-step-body">
                  <div className="tc-case-detail-step-line">
                    <span className="tc-case-detail-step-label">{t.stepAction}</span>
                    <span className="tc-case-detail-step-value">{step.action || '—'}</span>
                  </div>
                  <div className="tc-case-detail-step-line">
                    <span className="tc-case-detail-step-label">{t.stepExpected}</span>
                    <span className="tc-case-detail-step-value">{step.expected || '—'}</span>
                  </div>
                </div>
              </li>
            ))}
          </ol>
        ) : (
          <Typography.Text type="secondary">{t.noSteps}</Typography.Text>
        )}
      </section>

      <dl className="tc-case-detail-grid tc-case-detail-grid--meta">
        <div className="tc-case-detail-field">
          <dt className="tc-case-detail-label">{t.fieldTags}</dt>
          <dd className="tc-case-detail-value">
            {tags.length ? (
              <Space size={[4, 4]} wrap>
                {tags.map((tag) => <Tag key={tag}>{tag}</Tag>)}
              </Space>
            ) : '—'}
          </dd>
        </div>
        <div className="tc-case-detail-field">
          <dt className="tc-case-detail-label">{t.fieldRemark}</dt>
          <dd className="tc-case-detail-value">{item.remark || '—'}</dd>
        </div>
      </dl>
    </div>
  );
}
