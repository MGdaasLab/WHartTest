import { useEffect, useRef, type MutableRefObject, type RefObject } from 'react';
import logoUrl from '../assets/logo.svg';
import { parseCssRgb, rgba, type RgbTuple } from './LoginPage.color';

/**
 * 登录页粒子成形方案的背景画布引擎。
 * 粒子取自品牌 Logo 真实像素色并汇聚成形，可被光标拨散、输入会轻颤、提交时旋成涡流。
 * 颜色全部读取已计算的 CSS Token；页面隐藏即停 rAF；prefers-reduced-motion 只画静帧。
 */

/** 登录表单 → 背景画布的联动信号：直接改写同一个对象，不触发 React 重渲染。 */
export interface LoginSignals {
  /** 最近一次输入的时间戳（performance.now），变化即视为一次按键。 */
  typedAt: number;
  /** 是否正在提交登录。 */
  submitting: boolean;
}

const TAU = Math.PI * 2;

const FB_BLUE: RgbTuple = { r: 0, g: 170, b: 247 };
const FB_GREEN: RgbTuple = { r: 31, g: 180, b: 106 };

interface ShowPalette {
  blue: RgbTuple;
  green: RgbTuple;
  /** 深色主题下光晕透明度略高。 */
  isDark: boolean;
}

function readPalette(host: HTMLElement): ShowPalette {
  const s = getComputedStyle(host);
  return {
    blue: parseCssRgb(s.getPropertyValue('--accent-rgb'), FB_BLUE),
    green: parseCssRgb(s.getPropertyValue('--success-rgb'), FB_GREEN),
    isDark: document.documentElement.dataset.theme === 'dark',
  };
}

interface PointerState {
  x: number;
  y: number;
  active: boolean;
}

interface SceneEnv {
  ctx: CanvasRenderingContext2D;
  w: number;
  h: number;
  dpr: number;
  pal: ShowPalette;
  ptr: PointerState;
  signals: LoginSignals;
  reduce: boolean;
  /** 取页面内锚点元素相对画布的矩形；元素不存在或被隐藏时返回 null。 */
  anchor: (selector: string) => DOMRect | null;
  /** 静帧模式下请求重画一次（异步资源到货后调用）。 */
  invalidate: () => void;
}

interface Scene {
  layout: (env: SceneEnv) => void;
  frame: (env: SceneEnv, t: number, dt: number) => void;
  dispose?: () => void;
}

/* ============================================================
 * 12 · 粒子成形（Particle Logo）
 * ============================================================ */
interface LogoSample {
  nx: number;
  ny: number;
  col: string;
}

interface Particle extends LogoSample {
  tx: number;
  ty: number;
  x: number;
  y: number;
  vx: number;
  vy: number;
  delay: number;
}

/** 把品牌 Logo 画进离屏画布逐点取样：位置归一到 Logo 高度，颜色就是 Logo 自身的像素色。 */
function sampleLogo(img: HTMLImageElement, ratio: number): LogoSample[] {
  const SH = 160;
  const SW = Math.max(1, Math.round(SH * ratio));
  const c = document.createElement('canvas');
  c.width = SW;
  c.height = SH;
  const g = c.getContext('2d', { willReadFrequently: true });
  if (!g) return [];
  g.drawImage(img, 0, 0, SW, SH);
  let data: Uint8ClampedArray;
  try {
    data = g.getImageData(0, 0, SW, SH).data;
  } catch {
    return [];
  }
  const out: LogoSample[] = [];
  const step = 2.5;
  for (let y = step / 2; y < SH; y += step) {
    for (let x = step / 2; x < SW; x += step) {
      const ix = (Math.floor(y) * SW + Math.floor(x)) * 4;
      if (data[ix + 3] < 150) continue;
      out.push({ nx: x / SH, ny: y / SH, col: `rgb(${data[ix]},${data[ix + 1]},${data[ix + 2]})` });
    }
  }
  return out;
}

interface AmbientMote {
  rx: number;
  ry: number;
  r: number;
  speed: number;
  phase: number;
  useGreen: boolean;
}

function createAmbientMotes(count: number): AmbientMote[] {
  const motes: AmbientMote[] = [];
  for (let i = 0; i < count; i += 1) {
    // 确定性黄金角分布：静态帧与多屏尺寸下均呈现舒展星尘层次，不扎堆。
    const frac = (i + 0.5) / count;
    const angle = i * 2.39996323;
    const dist = 0.65 + Math.sqrt(frac) * 1.45;
    motes.push({
      rx: Math.cos(angle) * dist,
      ry: Math.sin(angle) * dist * 0.85,
      r: 1.1 + (i % 3) * 0.65,
      speed: 0.35 + (i % 5) * 0.14,
      phase: i * 1.17,
      useGreen: i % 3 === 0,
    });
  }
  return motes;
}

function createParticleScene(): Scene {
  let samples: LogoSample[] = [];
  let parts: Particle[] = [];
  const motes = createAmbientMotes(26);
  let ratio = 100.55 / 107.54;
  let ox = 0;
  let oy = 0;
  let size = 0;
  let hasBox = false;
  let introStart = -1;
  let lastTyped = 0;
  let shimmer = 0;
  let disposed = false;
  let envRef: SceneEnv | null = null;

  const build = (env: SceneEnv) => {
    if (!samples.length || !hasBox) return;
    const lcx = ox + (size * ratio) / 2;
    const lcy = oy + size / 2;
    const spread = Math.max(env.w, env.h) * 0.55;
    parts = samples.map((s) => {
      const tx = ox + s.nx * size;
      const ty = oy + s.ny * size;
      const a = Math.random() * TAU;
      const rr = 240 + Math.random() * spread;
      return {
        ...s,
        tx,
        ty,
        x: env.reduce ? tx : lcx + Math.cos(a) * rr,
        y: env.reduce ? ty : lcy + Math.sin(a) * rr,
        vx: 0,
        vy: 0,
        delay: env.reduce ? 0 : Math.random() * 0.7,
      };
    });
    introStart = -1;
  };

  const img = new Image();
  img.decoding = 'async';
  img.onload = () => {
    if (disposed) return;
    if (img.naturalWidth && img.naturalHeight) ratio = img.naturalWidth / img.naturalHeight;
    samples = sampleLogo(img, ratio);
    if (envRef) {
      build(envRef);
      envRef.invalidate();
    }
  };
  img.src = logoUrl;

  return {
    layout(env) {
      envRef = env;
      const box = env.anchor('[data-particle-anchor]');
      if (!box) {
        hasBox = false;
        return;
      }
      const nsize = Math.min(box.height, box.width / ratio);
      const changed = !hasBox || Math.abs(nsize - size) > 0.5 || Math.abs(box.x - ox) > 0.5 || Math.abs(box.y - oy) > 0.5;
      ox = box.x;
      oy = box.y + (box.height - nsize) / 2;
      size = nsize;
      hasBox = true;
      if (!changed) return;
      if (parts.length) {
        for (const p of parts) {
          p.tx = ox + p.nx * size;
          p.ty = oy + p.ny * size;
          if (env.reduce) {
            p.x = p.tx;
            p.y = p.ty;
          }
        }
      } else {
        build(env);
      }
    },

    frame(env, t, dt) {
      const { ctx, w, h, ptr, signals, pal } = env;
      ctx.clearRect(0, 0, w, h);
      if (!parts.length || !hasBox) return;
      if (introStart < 0) introStart = t;
      const it = t - introStart;

      if (signals.typedAt !== lastTyped) {
        lastTyped = signals.typedAt;
        shimmer = 1;
        for (const p of parts) {
          if (Math.random() < 0.16) {
            p.vx += (Math.random() - 0.5) * 320;
            p.vy += (Math.random() - 0.5) * 320;
          }
        }
      }
      shimmer = Math.max(0, shimmer - dt * 1.5);

      const lcx = ox + (size * ratio) / 2;
      const lcy = oy + size / 2;
      const alphaScale = pal.isDark ? 1.35 : 1;

      // 1. 双色柔和光晕（品牌蓝 + 翡翠绿错位铺光，按键输入时微微提亮）
      const blueGlow = ctx.createRadialGradient(
        lcx - size * 0.16,
        lcy - size * 0.12,
        0,
        lcx - size * 0.16,
        lcy - size * 0.12,
        size * 0.95,
      );
      blueGlow.addColorStop(0, rgba(pal.blue, (0.13 + shimmer * 0.07) * alphaScale));
      blueGlow.addColorStop(1, rgba(pal.blue, 0));
      ctx.fillStyle = blueGlow;
      ctx.fillRect(lcx - size * 1.3, lcy - size * 1.3, size * 2.6, size * 2.6);

      const greenGlow = ctx.createRadialGradient(
        lcx + size * 0.22,
        lcy + size * 0.18,
        0,
        lcx + size * 0.22,
        lcy + size * 0.18,
        size * 0.85,
      );
      greenGlow.addColorStop(0, rgba(pal.green, (0.1 + shimmer * 0.05) * alphaScale));
      greenGlow.addColorStop(1, rgba(pal.green, 0));
      ctx.fillStyle = greenGlow;
      ctx.fillRect(lcx - size * 1.3, lcy - size * 1.3, size * 2.6, size * 2.6);

      // 2. 精密验证双轨细环（保留外圈细虚线与内圈对称校准双弧，去掉两个高对比巡航光点）
      const motionT = env.reduce ? 0 : t;
      const spinMult = signals.submitting ? 2.6 : 1;
      const outerR = size * 0.72;
      const innerR = size * 0.59;

      ctx.save();
      ctx.translate(lcx, lcy);

      // 外圈极细虚线轨道
      ctx.save();
      ctx.rotate(motionT * 0.1 * spinMult);
      ctx.strokeStyle = rgba(pal.blue, 0.15 * alphaScale);
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 7]);
      ctx.beginPath();
      ctx.arc(0, 0, outerR, 0, TAU);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.restore();

      // 内圈反向校准对称双弧
      ctx.save();
      ctx.rotate(-motionT * 0.14 * spinMult + 0.35);
      ctx.strokeStyle = rgba(pal.green, 0.18 * alphaScale);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(0, 0, innerR, -0.55, 0.75);
      ctx.stroke();
      ctx.strokeStyle = rgba(pal.blue, 0.16 * alphaScale);
      ctx.beginPath();
      ctx.arc(0, 0, innerR, Math.PI - 0.55, Math.PI + 0.75);
      ctx.stroke();
      ctx.restore();
      ctx.restore();

      // 3. 周围轻漂浮星尘微粒（增强空间景深）
      for (const m of motes) {
        const mx = lcx + m.rx * size + Math.cos(motionT * m.speed + m.phase) * 7;
        const my = lcy + m.ry * size + Math.sin(motionT * m.speed * 0.9 + m.phase) * 7;
        const pulse = 0.22 + 0.18 * Math.sin(motionT * 1.4 + m.phase) + shimmer * 0.18;
        ctx.fillStyle = rgba(m.useGreen ? pal.green : pal.blue, Math.min(0.75, pulse * alphaScale));
        ctx.beginPath();
        ctx.arc(mx, my, m.r, 0, TAU);
        ctx.fill();
      }

      if (dt > 0) {
        const K = 42;
        const damp = Math.exp(-7.2 * dt);
        const repelR = 110;
        const repelR2 = repelR * repelR;
        for (const p of parts) {
          if (it < p.delay) continue;
          const bx = p.tx;
          const by = p.ty + Math.sin(t * 1.7 + p.tx * 0.022) * 1.1;
          p.vx += (bx - p.x) * K * dt;
          p.vy += (by - p.y) * K * dt;
          if (ptr.active) {
            const dx = p.x - ptr.x;
            const dy = p.y - ptr.y;
            const d2 = dx * dx + dy * dy;
            if (d2 < repelR2 && d2 > 0.01) {
              const d = Math.sqrt(d2);
              const f = 1 - d / repelR;
              p.vx += (dx / d) * f * 2600 * dt;
              p.vy += (dy / d) * f * 2600 * dt;
            }
          }
          if (signals.submitting) {
            const dx = p.x - lcx;
            const dy = p.y - lcy;
            const d = Math.hypot(dx, dy) || 1;
            p.vx += (-dy / d) * 1400 * dt - (dx / d) * 200 * dt;
            p.vy += (dx / d) * 1400 * dt - (dy / d) * 200 * dt;
          }
          p.vx *= damp;
          p.vy *= damp;
          p.x += p.vx * dt;
          p.y += p.vy * dt;
        }
      }

      const r = Math.max(1.4, size / 122) * (1 + shimmer * 0.25);
      for (const p of parts) {
        ctx.globalAlpha = it < p.delay ? 0.22 : Math.min(1, 0.22 + (it - p.delay) * 2.2);
        ctx.fillStyle = p.col;
        ctx.beginPath();
        ctx.arc(p.x, p.y, r, 0, TAU);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    },

    dispose() {
      disposed = true;
      img.onload = null;
    },
  };
}

interface LoginShowcaseCanvasProps {
  hostRef: RefObject<HTMLDivElement | null>;
  themeKey: string;
  signalRef: MutableRefObject<LoginSignals>;
}

export function LoginShowcaseCanvas({ hostRef, themeKey, signalRef }: LoginShowcaseCanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useEffect(() => {
    const host = hostRef.current;
    const canvas = canvasRef.current;
    if (!host || !canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const scene = createParticleScene();

    const reduce =
      typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    let rect = canvas.getBoundingClientRect();
    const ptr: PointerState = { x: -9999, y: -9999, active: false };
    const env: SceneEnv = {
      ctx,
      w: 1,
      h: 1,
      dpr: 1,
      pal: readPalette(host),
      ptr,
      signals: signalRef.current,
      reduce,
      anchor: (selector) => {
        const el = host.querySelector(selector);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) return null;
        return new DOMRect(r.left - rect.left, r.top - rect.top, r.width, r.height);
      },
      invalidate: () => {
        if (reduce) scene.frame(env, 0, 0);
      },
    };

    let raf = 0;
    let start = 0;
    let last = 0;
    let frameNo = 0;

    const relayout = () => {
      rect = canvas.getBoundingClientRect();
      scene.layout(env);
      if (reduce) scene.frame(env, 0, 0);
    };

    const resize = () => {
      rect = canvas.getBoundingClientRect();
      env.w = Math.max(1, Math.round(rect.width));
      env.h = Math.max(1, Math.round(rect.height));
      env.dpr = Math.min(2, window.devicePixelRatio || 1);
      canvas.width = Math.round(env.w * env.dpr);
      canvas.height = Math.round(env.h * env.dpr);
      ctx.setTransform(env.dpr, 0, 0, env.dpr, 0, 0);
      relayout();
    };

    const tick = (now: number) => {
      if (document.hidden) {
        raf = 0;
        return;
      }
      if (!start) start = now;
      const dt = last ? Math.min(0.05, (now - last) / 1000) : 1 / 60;
      last = now;
      frameNo += 1;
      if (frameNo % 30 === 0) {
        rect = canvas.getBoundingClientRect();
        scene.layout(env);
      }
      env.signals = signalRef.current;
      scene.frame(env, (now - start) / 1000, dt);
      raf = requestAnimationFrame(tick);
    };

    const onMove = (e: PointerEvent) => {
      if (e.pointerType === 'touch') return;
      ptr.x = e.clientX - rect.left;
      ptr.y = e.clientY - rect.top;
      ptr.active = true;
    };
    const onOut = (e: MouseEvent) => {
      if (!e.relatedTarget) ptr.active = false;
    };
    const onVisibility = () => {
      if (!document.hidden && !reduce && !raf) {
        last = 0;
        raf = requestAnimationFrame(tick);
      }
    };
    const onLayoutHint = () => relayout();

    resize();
    // 进场动画结束、主题切换落定后再取一次锚点与调色板
    const settle = window.setTimeout(() => {
      env.pal = readPalette(host);
      relayout();
    }, 520);
    if (!reduce) raf = requestAnimationFrame(tick);

    window.addEventListener('resize', resize);
    window.addEventListener('pointermove', onMove);
    window.addEventListener('mouseout', onOut);
    document.addEventListener('visibilitychange', onVisibility);
    host.addEventListener('wharttest:login-layout', onLayoutHint);

    return () => {
      cancelAnimationFrame(raf);
      window.clearTimeout(settle);
      scene.dispose?.();
      window.removeEventListener('resize', resize);
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('mouseout', onOut);
      document.removeEventListener('visibilitychange', onVisibility);
      host.removeEventListener('wharttest:login-layout', onLayoutHint);
    };
  }, [hostRef, signalRef, themeKey]);

  return <canvas ref={canvasRef} className="login-matrix" aria-hidden="true" />;
}