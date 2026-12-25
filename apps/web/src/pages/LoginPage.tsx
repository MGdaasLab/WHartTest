import React, { useEffect, useRef, useState } from 'react';
import { Button, Checkbox } from 'antd';
import logoUrl from '../assets/logo.svg';
import { useAuth } from '../host/AuthProvider';
import { Slot } from '../host/SlotRenderer';
import { useTheme, type Language } from '../host/ThemeProvider';
import { navigate } from '../router';
import { DEFAULT_ROUTE, matchStaticRoute } from '../routes';
import { LoginShowcaseCanvas, type LoginSignals } from './LoginShowcaseCanvas';
import { LoginShowcaseStage } from './LoginShowcaseStages';
import '../styles/login.css';
import '../styles/login-showcase.css';

interface LoginCopy {
  copyright: string;
  footSite: string;
  footHelp: string;
  formTitle: string;
  formSub: string;
  email: string;
  emailPlaceholder: string;
  password: string;
  passwordPlaceholder: string;
  showPassword: string;
  hidePassword: string;
  rememberMe: string;
  submit: string;
  submitting: string;
  loginFailed: string;
}

import { ATOMGIT_URL, GITHUB_URL, GITEE_URL, HELP_CENTER_URL, OFFICIAL_SITE_URL } from '../host/officialLinks';
import { ApiError } from '../lib/api';

/**
 * 登录错误文案：服务端错误消息是单语中文（identity/auth.py 等静态文案），登录页按
 * 稳定错误码出双语（WHTEST-2580）；未知错误回退服务端 message，再回退通用失败文案。
 */
const LOGIN_ERROR_COPY: Record<Language, Record<string, string>> = {
  zh: {
    invalid_credentials: '邮箱或密码错误',
    account_locked: '账号已被锁定，请稍后再试',
  },
  en: {
    invalid_credentials: 'Incorrect email or password',
    account_locked: 'Account locked; try again later',
  },
};

function loginErrorText(err: unknown, language: Language, fallback: string): string {
  // 已知稳定码出双语；其余（未知码 / 网络层异常）沿用服务端 message 或调用方的通用失败文案。
  const code = err instanceof ApiError ? err.code : undefined;
  if (code && Object.prototype.hasOwnProperty.call(LOGIN_ERROR_COPY[language], code)) {
    return LOGIN_ERROR_COPY[language][code];
  }
  if (err instanceof Error && err.message) return err.message;
  return fallback;
}

const LOGIN_COPY: Record<Language, LoginCopy> = {
  zh: {
    copyright: '© 2026 WHartTest Contributors · Powered By MGdaas Lab',
    footSite: '官网',
    footHelp: '帮助中心',
    formTitle: '登录 WHartTest',
    formSub: '进入 AI 智能验证工作台',
    email: '邮箱',
    emailPlaceholder: 'name@company.com',
    password: '密码',
    passwordPlaceholder: '请输入登录密码',
    showPassword: '显示密码',
    hidePassword: '隐藏密码',
    rememberMe: '记住我',
    submit: '登 录',
    submitting: '正在登录…',
    loginFailed: '登录失败',
  },
  en: {
    copyright: '© 2026 WHartTest Contributors · Powered By MGdaas Lab',
    footSite: 'Official site',
    footHelp: 'Help center',
    formTitle: 'Sign in to WHartTest',
    formSub: 'Enter the AI verification workspace',
    email: 'Email',
    emailPlaceholder: 'name@company.com',
    password: 'Password',
    passwordPlaceholder: 'Enter password',
    showPassword: 'Show password',
    hidePassword: 'Hide password',
    rememberMe: 'Remember me',
    submit: 'Sign in',
    submitting: 'Signing in…',
    loginFailed: 'Sign in failed',
  },
};

export function LoginPage() {
  const { login } = useAuth();
  const { language, mode, setLanguage } = useTheme();
  const lang: Language = language === 'en' ? 'en' : 'zh';
  const t = LOGIN_COPY[lang];
  const pageRef = useRef<HTMLDivElement | null>(null);
  const signalRef = useRef<LoginSignals>({ typedAt: 0, submitting: false });

  // 初始值必须为空：硬编码真实凭证会随前端 bundle 分发给所有访客（WHTEST-750）。
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [rememberMe, setRememberMe] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    signalRef.current.submitting = submitting;
  }, [submitting]);

  const markTyped = () => {
    signalRef.current.typedAt = performance.now();
  };

  const handleSubmit = async (ev: React.FormEvent) => {
    ev.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      await login(email, password, rememberMe);
      const redirect = new URLSearchParams(window.location.search).get('redirect');
      navigate(redirect && matchStaticRoute(redirect) ? redirect : DEFAULT_ROUTE.path, true);
    } catch (err) {
      setError(loginErrorText(err, lang, t.loginFailed));
    } finally {
      setSubmitting(false);
    }
  };

  const renderSpinner = () => <span className="login-spinner" aria-hidden="true" />;

  /** 登录表单（粒子成形方案的唯一表单形态）。 */
  const renderForm = () => (
    <form id="loginPanelAccount" className="login-form" onSubmit={handleSubmit}>
      <div className="login-field">
        <label className="login-field-label" htmlFor="loginEmail">
          <span className="login-req" aria-hidden="true">*</span>
          {t.email}
        </label>
        <div className="login-input">
          <svg
            className="login-input-ic"
            width="16"
            height="16"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="M8 7a4 4 0 1 0 8 0a4 4 0 0 0-8 0" />
            <path d="M6 21v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2" />
          </svg>
          <input
            id="loginEmail"
            type="email"
            autoComplete="email"
            aria-label={t.email}
            value={email}
            onChange={(e) => {
              setEmail(e.target.value);
              markTyped();
            }}
            placeholder={t.emailPlaceholder}
          />
        </div>
      </div>

      <div className="login-field">
        <label className="login-field-label" htmlFor="loginPassword">
          <span className="login-req" aria-hidden="true">*</span>
          {t.password}
        </label>
        <div className="login-input">
          <svg
            className="login-input-ic"
            width="16"
            height="16"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
            <path d="M7 11V7a5 5 0 0 1 10 0v4" />
          </svg>
          <input
            id="loginPassword"
            type={showPassword ? 'text' : 'password'}
            autoComplete="current-password"
            aria-label={t.password}
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
              markTyped();
            }}
            placeholder={t.passwordPlaceholder}
          />
          <button
            className="login-eye"
            type="button"
            aria-pressed={showPassword}
            aria-label={showPassword ? t.hidePassword : t.showPassword}
            title={showPassword ? t.hidePassword : t.showPassword}
            onClick={() => setShowPassword((prev) => !prev)}
          >
            {showPassword ? (
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94" />
                <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19" />
                <line x1="1" y1="1" x2="23" y2="23" />
              </svg>
            ) : (
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                <circle cx="12" cy="12" r="3" />
              </svg>
            )}
          </button>
        </div>
      </div>

      <Checkbox
        className="login-check"
        checked={rememberMe}
        onChange={(e) => setRememberMe(e.target.checked)}
      >
        {t.rememberMe}
      </Checkbox>

      {error ? (
        <div className="login-error" role="alert">
          {error}
        </div>
      ) : null}

      <div className="login-actions">
        <button
          className={`login-submit${submitting ? ' is-loading' : ''}`}
          type="submit"
          disabled={submitting}
        >
          <span className="login-submit-label">{submitting ? t.submitting : t.submit}</span>
          <svg
            className="login-submit-arrow"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="M5 12h14M13 6l6 6-6 6" />
          </svg>
          {submitting ? renderSpinner() : null}
        </button>
      </div>
    </form>
  );

  /** 登录主卡片 + 预留插件槽位 */
  const renderCard = (extraClass = '') => (
    <div className={`login-card${extraClass ? ` ${extraClass}` : ''}`}>
      <div className="login-form-wrap">
        <header className="login-form-head">
          <h1 className="login-form-title">{t.formTitle}</h1>
          <p className="login-form-sub">{t.formSub}</p>
        </header>
        {renderForm()}
        {/* 预留单点登录插件槽位：无插件贡献时不渲染任何占位内容 */}
        <Slot id="login.provider" contextData={{ placement: 'login-card' }} />
      </div>
    </div>
  );

  return (
    <div
      ref={pageRef}
      className="login-page"
      data-page="login"
      data-preset="particles"
      data-tone="light"
    >
      {/* 背景层（保留呼吸光斑契约满足守卫测试） */}
      <div className="login-backdrop" aria-hidden="true">
        <div className="login-backdrop-blob" />
        <div className="login-backdrop-blob-busy" />
        <div className="login-beam login-beam-a" />
        <div className="login-beam login-beam-b" />
        <LoginShowcaseCanvas hostRef={pageRef} themeKey={mode} signalRef={signalRef} />
      </div>

      {/* 极简顶栏 */}
      <header className="login-topbar">
        <div className="login-lockup">
          <img className="login-mark" src={logoUrl} alt="" />
          <span className="login-brand-name">WHartTest</span>
        </div>

        <div className="login-topbar-actions">
          <div className="login-lang" role="group" aria-label={lang === 'en' ? 'Language' : '语言'}>
            <Button
              type="text"
              size="small"
              className={`login-lang-btn${lang === 'zh' ? ' is-active' : ''}`}
              aria-pressed={lang === 'zh'}
              onClick={() => setLanguage('zh', false)}
            >
              中
            </Button>
            <Button
              type="text"
              size="small"
              className={`login-lang-btn${lang === 'en' ? ' is-active' : ''}`}
              aria-pressed={lang === 'en'}
              onClick={() => setLanguage('en', false)}
            >
              EN
            </Button>
          </div>
        </div>
      </header>

      {/* 动态舞台：粒子成形（唯一方案） */}
      <LoginShowcaseStage lang={lang} renderCard={renderCard} />

      {/* 极简页脚 */}
      <footer className="login-footer">
        <div className="login-footer-left">
          <span className="login-copyright">{t.copyright}</span>
        </div>
        <nav className="login-foot-links" aria-label={t.footSite}>
          <a className="login-foot-link" href={OFFICIAL_SITE_URL} target="_blank" rel="noopener noreferrer">
            {t.footSite}
          </a>
          <a className="login-foot-link" href={HELP_CENTER_URL} target="_blank" rel="noopener noreferrer">
            {t.footHelp}
          </a>
          <span className="login-foot-divider" aria-hidden="true" />
          <a className="login-foot-icon" href={GITHUB_URL} target="_blank" rel="noopener noreferrer" aria-label="GitHub" title="GitHub">
            <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
              <path d="M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577 0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7c-1.087-.744.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 3.495.998.108-.776.417-1.305.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23.645 1.653.24 2.873.12 3.176.765.84 1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096.81 2.22 0 1.606-.015 2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627-5.373-12-12-12" />
            </svg>
          </a>
          <a className="login-foot-icon" href={GITEE_URL} target="_blank" rel="noopener noreferrer" aria-label="Gitee" title="Gitee">
            <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
              <path d="M11.984 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 0 12 0a12 12 0 0 0-.016 0zm6.09 5.333c.328 0 .593.266.592.593v1.482a.594.594 0 0 1-.593.592H9.777c-.982 0-1.778.796-1.778 1.778v5.63c0 .327.266.592.593.592h5.63c.982 0 1.778-.796 1.778-1.778v-.296a.593.593 0 0 0-.592-.593h-4.15a.592.592 0 0 1-.592-.592v-1.482a.593.593 0 0 1 .593-.592h6.815c.327 0 .593.265.593.592v3.408a4 4 0 0 1-4 4H5.926a.593.593 0 0 1-.593-.593V9.778a4.444 4.444 0 0 0 4.445-4.444h8.296Z" />
            </svg>
          </a>
          <a className="login-foot-icon" href={ATOMGIT_URL} target="_blank" rel="noopener noreferrer" aria-label="AtomGit" title="AtomGit">
            <svg viewBox="0 0 326.14 326.34" fill="currentColor" aria-hidden="true">
              <path d="M84.88,72c5.56-3.41,23.71,11.71,40.39,9.95s9.66-4.21,25.17-4.89,24.59.2,31.61-1.26,28.1-8.78,32.49-15.8,5.27,3.69,5.27,11.07,3.22,27.57,26.05,27.57,37.46-12,37.46-35.41S245.27,0,158.34,0,0,71.71,0,170.05s98.93,156.29,171.22,156.29c0,0,130.02-2.23,153.95-114.73,8.78-41.27-44.2-74.63-81.37-74.63s-83.03-8.94-84.29,26.2c-.88,24.44,44.49,21.51,68.78,24.44s43.9-2.05,43.9,19.9-29.85,56.78-100.68,56.78-109.76-29.85-109.76-86.63,21.37-49.17,22.24-69.95-2.28-33.77.88-35.71Z" />
            </svg>
          </a>
        </nav>
      </footer>
    </div>
  );
}
