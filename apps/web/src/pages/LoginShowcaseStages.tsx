import type { ReactNode } from 'react';
import type { Language } from '../host/ThemeProvider';

/**
 * 登录页粒子成形舞台的构图与文案。
 * 背景动效在 LoginShowcaseCanvas.tsx；这里只放 DOM 结构与画布锚点（data-* 属性）。
 */

interface StagePillar {
  title: string;
  desc: string;
}

interface StageCopy {
  eyebrow: string;
  eyebrowTag: string;
  pre: string;
  em: string;
  post: string;
  sub: string;
  lead: string;
  pillars: readonly StagePillar[];
}

const STAGE_COPY: Record<Language, StageCopy> = {
  zh: {
    eyebrow: 'AI 智能验证与质量保障平台',
    eyebrowTag: '功能即插件',
    pre: 'AI Coding 时代的',
    em: '质量防线',
    post: '',
    sub: '每一次 AI 代码提交，自动对齐需求基线、执行回归并留存可审计证据。',
    lead: '变更即验证，交付即可信。',
    pillars: [
      { title: '多智能体协同', desc: '自主探索与全链路回归' },
      { title: '插件即能力', desc: 'T0 / T1 / T2 隔离扩展' },
      { title: '全流程留痕', desc: '需求基线与可审计交付' },
    ],
  },
  en: {
    eyebrow: 'AI Verification & Quality Assurance Platform',
    eyebrowTag: 'Plugins as Features',
    pre: 'Quality Defense for the ',
    em: 'AI Coding Era',
    post: '',
    sub: 'Every AI commit aligns with requirements, runs regressions, and leaves auditable evidence. ',
    lead: 'Verify on change. Ship with trust.',
    pillars: [
      { title: 'Multi-Agent', desc: 'Autonomous full-stack runs' },
      { title: 'Plugin Kernel', desc: 'T0 / T1 / T2 sandboxed tiers' },
      { title: 'Audit Trail', desc: 'Traceable release evidence' },
    ],
  },
};

function Headline({ copy }: { copy: StageCopy }) {
  return (
    <h2 className="sc-headline">
      {copy.pre ? <span className="sc-headline-kicker">{copy.pre}</span> : null}
      <em>{copy.em}</em>
      {copy.post}
    </h2>
  );
}


interface LoginShowcaseStageProps {
  lang: Language;
  renderCard: (extraClass?: string) => ReactNode;
}

export function LoginShowcaseStage({ lang, renderCard }: LoginShowcaseStageProps) {
  const copy = STAGE_COPY[lang];

  return (
    <main className="login-stage stage-particles">
      <section className="pt-left">
        <div className="pt-hero-row">
          <div className="pt-anchor" data-particle-anchor aria-hidden="true" />
          <div className="pt-hero-head">
            <div className="sc-eyebrow">
              <span className="sc-eyebrow-dot" aria-hidden="true" />
              <span className="sc-eyebrow-text">{copy.eyebrow}</span>
              <span className="sc-eyebrow-tag">{copy.eyebrowTag}</span>
            </div>
            <Headline copy={copy} />
          </div>
        </div>
        <p className="sc-sub">
          {copy.sub}
          <strong className="sc-lead">{copy.lead}</strong>
        </p>
        <dl className="pt-pillars">
          {copy.pillars.map((item) => (
            <div className="pt-pillar" key={item.title}>
              <dt>{item.title}</dt>
              <dd>{item.desc}</dd>
            </div>
          ))}
        </dl>
      </section>
      <section className="pt-right">{renderCard('is-particles-card')}</section>
    </main>
  );
}
