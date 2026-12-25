"""内置快捷对话形象「软胶放大镜小精灵」的自包含 HTML。

由上传的 420px 展示卡片裁成 100% 视口的头像版：保留软胶放大镜小精灵的 SVG、
五套动作动画与自动轮播脚本，去掉外框、状态栏与动作按钮，适配 32–120px 的沙箱 iframe。
"""

DEFAULT_JELLY_AVATAR_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>软胶放大镜小精灵</title>
<style>
  * {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
    user-select: none;
    -webkit-user-select: none;
  }

  html, body {
    width: 420px;
    background: transparent;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif;
    overflow: hidden;
  }

  .card {
    width: 420px;
    padding: 18px 18px 16px;
    border-radius: 24px;
    background: #ffffff;
    border: 1.5px solid rgba(34, 168, 242, 0.24);
    box-shadow: 0 18px 42px -12px rgba(11, 119, 199, 0.14), 0 0 0 4px rgba(224, 242, 254, 0.45);
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 10px;
  }

  .status-bar {
    width: 100%;
    padding: 9px 14px;
    border-radius: 14px;
    background: linear-gradient(135deg, #f0f9ff 0%, #f0fdf4 100%);
    border: 1px solid rgba(34, 168, 242, 0.2);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-size: 13px;
    color: #0f172a;
  }

  .status-left {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .status-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #22a8f2;
    box-shadow: 0 0 0 3px rgba(34, 168, 242, 0.2);
    transition: background 0.25s ease, box-shadow 0.25s ease;
  }

  .card[data-action="inspect"] .status-dot {
    background: #0ea5e9;
    box-shadow: 0 0 0 3px rgba(14, 165, 233, 0.26);
  }
  .card[data-action="bug"] .status-dot {
    background: #f59e0b;
    box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.24);
  }
  .card[data-action="pass"] .status-dot {
    background: #22c55e;
    box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.24);
  }
  .card[data-action="sleep"] .status-dot {
    background: #94a3b8;
    box-shadow: 0 0 0 3px rgba(148, 163, 184, 0.22);
  }

  .action-tag {
    font-size: 11px;
    font-weight: 600;
    padding: 2px 8px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.92);
    color: #0284c7;
    border: 1px solid rgba(14, 165, 233, 0.2);
  }

  .stage {
    position: relative;
    width: 310px;
    height: 292px;
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    -webkit-tap-highlight-color: transparent;
  }

  svg#jelly {
    width: 288px;
    height: 288px;
    overflow: visible;
  }

  /* ---- Rig Origins ---- */
  .lj-char { transform-origin: 256px 436px; }
  .lj-loupe { transform-origin: 368px 286px; transition: transform 0.34s cubic-bezier(0.34, 1.56, 0.64, 1); }
  .lj-arm-l { transform-origin: 128px 312px; transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1); }
  .lj-sprout { transform-origin: 253px 122px; }
  .lj-eyes-idle { transform-origin: 248px 272px; }
  .lj-shadow { transform-origin: 256px 456px; }

  .lj-eyes-pass, .lj-eyes-bug, .lj-eyes-sleep,
  .lj-mouth-bug, .lj-mouth-sleep, .lj-scan-fx, .lj-bug-fx, .lj-pass-fx, .lj-sleep-fx {
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.18s ease;
  }

  /* ---- 1. IDLE (软胶待机) ---- */
  .card[data-action="idle"] .lj-char { animation: ljSquish 3s ease-in-out infinite; }
  .card[data-action="idle"] .lj-loupe { animation: ljScan 3.4s ease-in-out infinite; }
  .card[data-action="idle"] .lj-eyes-idle { animation: ljBlink 4.5s ease-in-out infinite; }
  .card[data-action="idle"] .lj-sprout { animation: ljSproutSway 2.8s ease-in-out infinite; }

  /* ---- 2. INSPECT (放大排查) ---- */
  .card[data-action="inspect"] .lj-char { animation: ljInspectLean 2.2s ease-in-out infinite; }
  .card[data-action="inspect"] .lj-loupe {
    animation: ljLoupeSearch 2.2s ease-in-out infinite;
  }
  .card[data-action="inspect"] .lj-sprout { animation: ljSproutPerk 1.1s ease-in-out infinite; }
  .card[data-action="inspect"] .lj-scan-fx {
    opacity: 1;
    transform-origin: 390px 188px;
    animation: ljScanRing 1.5s ease-out infinite;
  }

  /* ---- 3. BUG FOUND (发现 Bug) ---- */
  .card[data-action="bug"] .lj-eyes-idle,
  .card[data-action="bug"] .lj-mouth-idle { opacity: 0; }
  .card[data-action="bug"] .lj-eyes-bug,
  .card[data-action="bug"] .lj-mouth-bug { opacity: 1; }
  .card[data-action="bug"] .lj-char { animation: ljShockJump 0.7s cubic-bezier(0.34, 1.56, 0.64, 1) infinite; }
  .card[data-action="bug"] .lj-loupe { transform: translate(-18px, -16px) rotate(-14deg) scale(1.06); }
  .card[data-action="bug"] .lj-arm-l { transform: rotate(28deg) translateY(-10px); }
  .card[data-action="bug"] .lj-bug-fx {
    opacity: 1;
    transform-origin: 112px 136px;
    animation: ljBugShake 0.8s ease-in-out infinite;
  }

  /* ---- 4. PASS (验证通过) ---- */
  .card[data-action="pass"] .lj-eyes-idle { opacity: 0; }
  .card[data-action="pass"] .lj-eyes-pass { opacity: 1; }
  .card[data-action="pass"] .lj-char { animation: ljHappyHop 0.88s cubic-bezier(0.34, 1.56, 0.64, 1) infinite; }
  .card[data-action="pass"] .lj-shadow { animation: ljShadowHop 0.88s ease-in-out infinite; }
  .card[data-action="pass"] .lj-arm-l { animation: ljWaveLeft 0.65s ease-in-out infinite; }
  .card[data-action="pass"] .lj-loupe { animation: ljLoupeCheer 0.88s ease-in-out infinite; }
  .card[data-action="pass"] .lj-sprout { animation: ljSproutPerk 0.6s ease-in-out infinite; }
  .card[data-action="pass"] .lj-pass-fx {
    opacity: 1;
    animation: ljPassFloat 1.5s ease-in-out infinite;
  }

  /* ---- 5. SLEEP (打盹休息) ---- */
  .card[data-action="sleep"] .lj-eyes-idle,
  .card[data-action="sleep"] .lj-mouth-idle { opacity: 0; }
  .card[data-action="sleep"] .lj-eyes-sleep,
  .card[data-action="sleep"] .lj-mouth-sleep { opacity: 1; }
  .card[data-action="sleep"] .lj-sleep-bubble {
    transform-origin: 256px 302px;
    animation: ljBubbleBreath 2.8s ease-in-out infinite;
  }
  .card[data-action="sleep"] .lj-char { animation: ljMochiMelt 3.6s ease-in-out infinite; }
  .card[data-action="sleep"] .lj-loupe { transform: translate(12px, 34px) rotate(18deg); }
  .card[data-action="sleep"] .lj-sprout { transform: rotate(-10deg); }
  .card[data-action="sleep"] .lj-sleep-fx {
    opacity: 1;
    animation: ljZzzFloat 2.6s ease-in-out infinite;
  }

  /* Controls */
  .controls {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 6px;
    width: 100%;
  }

  .act-btn {
    padding: 6px 11px;
    border-radius: 999px;
    border: 1px solid rgba(34, 168, 242, 0.22);
    background: #f8fafc;
    color: #334155;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.18s ease;
  }

  .act-btn:hover {
    background: #f0f9ff;
    border-color: rgba(14, 165, 233, 0.45);
    color: #0284c7;
    transform: translateY(-1px);
  }

  .act-btn.active {
    background: linear-gradient(135deg, #0ea5e9 0%, #22c55e 100%);
    border-color: transparent;
    color: #ffffff;
    box-shadow: 0 4px 12px -3px rgba(14, 165, 233, 0.38);
  }

  @keyframes ljSquish {
    0%, 100% { transform: scale(1, 1) translateY(0); }
    48% { transform: scale(1.03, 0.96) translateY(3px); }
    75% { transform: scale(0.98, 1.03) translateY(-6px); }
  }
  @keyframes ljScan {
    0%, 100% { transform: rotate(0deg); }
    50% { transform: rotate(-8deg) translate(-4px, -4px); }
  }
  @keyframes ljBlink {
    0%, 92%, 100% { transform: scaleY(1); }
    96% { transform: scaleY(0.08); }
  }
  @keyframes ljSproutSway {
    0%, 100% { transform: rotate(-4deg); }
    50% { transform: rotate(5deg); }
  }
  @keyframes ljSproutPerk {
    0%, 100% { transform: scale(1) rotate(-3deg); }
    50% { transform: scale(1.08) rotate(5deg); }
  }
  @keyframes ljInspectLean {
    0%, 100% { transform: rotate(2deg) translateY(0); }
    50% { transform: rotate(6deg) translateY(-3px); }
  }
  @keyframes ljLoupeSearch {
    0%, 100% { transform: translate(-76px, 26px) rotate(-18deg) scale(1.12); }
    50% { transform: translate(-44px, 8px) rotate(-8deg) scale(1.16); }
  }
  @keyframes ljScanRing {
    0% { transform: scale(0.82); opacity: 0.85; }
    100% { transform: scale(1.32); opacity: 0; }
  }
  @keyframes ljShockJump {
    0%, 100% { transform: scale(1.04, 0.95) translateY(4px); }
    45% { transform: scale(0.96, 1.05) translateY(-12px); }
  }
  @keyframes ljBugShake {
    0%, 100% { transform: rotate(-6deg) scale(1); }
    50% { transform: rotate(6deg) scale(1.08); }
  }
  @keyframes ljHappyHop {
    0%, 100% { transform: scale(1.05, 0.93) translateY(6px); }
    45% { transform: scale(0.96, 1.05) translateY(-18px); }
  }
  @keyframes ljShadowHop {
    0%, 100% { transform: scaleX(1.05); opacity: 0.9; }
    45% { transform: scaleX(0.76); opacity: 0.45; }
  }
  @keyframes ljWaveLeft {
    0%, 100% { transform: rotate(10deg); }
    50% { transform: rotate(42deg) translateY(-6px); }
  }
  @keyframes ljLoupeCheer {
    0%, 100% { transform: rotate(0deg); }
    50% { transform: rotate(-16deg) translateY(-12px); }
  }
  @keyframes ljPassFloat {
    0%, 100% { transform: translateY(2px) scale(0.95); opacity: 0.85; }
    50% { transform: translateY(-6px) scale(1.08); opacity: 1; }
  }
  @keyframes ljMochiMelt {
    0%, 100% { transform: scale(1.06, 0.91) translateY(10px); }
    50% { transform: scale(1.09, 0.88) translateY(14px); }
  }
  @keyframes ljZzzFloat {
    0% { transform: translate(0, 10px) scale(0.85); opacity: 0; }
    40% { opacity: 1; }
    100% { transform: translate(14px, -16px) scale(1.1); opacity: 0; }
  }
  @keyframes ljBubbleBreath {
    0%, 100% { transform: scale(0.88); }
    50% { transform: scale(1.12); }
  }

  /* ---- Avatar compact overrides: fill the host iframe, drop widget chrome ---- */
  html, body {
    width: 100%;
    height: 100%;
    margin: 0;
    padding: 0;
    background: transparent;
    overflow: hidden;
  }
  body {
    display: flex;
    align-items: center;
    justify-content: center;
  }
  .card {
    width: 100%;
    height: 100%;
    padding: 0;
    border: 0;
    border-radius: 0;
    background: transparent;
    box-shadow: none;
    gap: 0;
    display: flex;
    align-items: center;
    justify-content: center;
  }
  .stage {
    width: 100%;
    height: 100%;
    flex: 1 1 auto;
  }
  svg#jelly {
    width: 100%;
    height: 100%;
    max-width: 100%;
    max-height: 100%;
  }
  .ground-shadow { display: none; }
</style>
</head>
<body>
  <div class="card" id="card" data-action="idle">
    <div class="stage" id="stage" title="软胶放大镜小精灵">
      <svg id="jelly" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" fill="none" role="img" aria-label="软胶放大镜小精灵">
        <defs>
          <radialGradient id="lj-body" cx="38%" cy="28%" r="72%" fx="36%" fy="24%">
            <stop offset="0%" stop-color="#D4F3FF"/>
            <stop offset="32%" stop-color="#76D6FF"/>
            <stop offset="72%" stop-color="#22A8F2"/>
            <stop offset="100%" stop-color="#0B77C7"/>
          </radialGradient>
          <radialGradient id="lj-belly" cx="50%" cy="42%" r="58%">
            <stop offset="0%" stop-color="#FFFFFF"/>
            <stop offset="72%" stop-color="#EDF7FF"/>
            <stop offset="100%" stop-color="#C8E5FA"/>
          </radialGradient>
          <radialGradient id="lj-limb" cx="36%" cy="30%" r="68%">
            <stop offset="0%" stop-color="#AEE7FF"/>
            <stop offset="56%" stop-color="#2EB4F8"/>
            <stop offset="100%" stop-color="#0C78C9"/>
          </radialGradient>
          <linearGradient id="lj-rim" x1="120" y1="74" x2="270" y2="230" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#FFFFFF"/>
            <stop offset="52%" stop-color="#E4F2FC"/>
            <stop offset="100%" stop-color="#A9CDE8"/>
          </linearGradient>
          <radialGradient id="lj-glass" cx="35%" cy="30%" r="70%">
            <stop offset="0%" stop-color="#FFFFFF" stop-opacity=".86"/>
            <stop offset="48%" stop-color="#B9F4FF" stop-opacity=".46"/>
            <stop offset="100%" stop-color="#22B8FF" stop-opacity=".30"/>
          </radialGradient>
          <linearGradient id="lj-handle" x1="254" y1="204" x2="310" y2="256" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#9BE86D"/>
            <stop offset="55%" stop-color="#6DBA46"/>
            <stop offset="100%" stop-color="#408824"/>
          </linearGradient>
          <radialGradient id="lj-ground" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stop-color="#0B4F8A" stop-opacity=".22"/>
            <stop offset="100%" stop-color="#0B4F8A" stop-opacity="0"/>
          </radialGradient>
          <filter id="lj-soft" filterUnits="userSpaceOnUse" x="0" y="0" width="512" height="512">
            <feGaussianBlur stdDeviation="8"/>
          </filter>
        </defs>

        <!-- Contact Shadow -->
        <ellipse class="lj-shadow" cx="256" cy="456" rx="134" ry="22" fill="url(#lj-ground)"/>

        <g class="lj-char">
          <!-- Matte Clay Feet -->
          <ellipse cx="198" cy="426" rx="44" ry="30" fill="url(#lj-limb)"/>
          <ellipse cx="310" cy="426" rx="44" ry="30" fill="url(#lj-limb)"/>

          <!-- Mochi Body -->
          <path d="M254 114 C346 114 402 184 404 282 C406 376 346 436 254 436 C162 436 102 376 104 282 C106 184 162 114 254 114 Z" fill="url(#lj-body)"/>
          <ellipse cx="188" cy="176" rx="54" ry="28" transform="rotate(-24 188 176)" fill="#FFFFFF" opacity=".36" filter="url(#lj-soft)"/>

          <!-- Sprout Bud -->
          <g class="lj-sprout">
            <path d="M252 122 C248 92 228 74 206 76 C214 96 230 112 252 122 Z" fill="url(#lj-handle)"/>
            <path d="M254 122 C264 90 288 76 306 84 C296 102 278 114 254 122 Z" fill="#8BE25A"/>
          </g>

          <!-- Tummy Patch -->
          <ellipse cx="250" cy="348" rx="94" ry="66" fill="url(#lj-belly)"/>
          <path d="M168 372 C196 410 304 410 332 372 C314 404 286 418 250 418 C214 418 186 404 168 372 Z" fill="#A9D2F2" opacity=".62"/>

          <!-- Blush -->
          <ellipse cx="164" cy="306" rx="22" ry="13" fill="#FF98A8" opacity=".46"/>
          <ellipse cx="332" cy="306" rx="22" ry="13" fill="#FF98A8" opacity=".46"/>

          <!-- Eyes: Idle -->
          <g class="lj-eyes-idle">
            <circle cx="198" cy="272" r="22" fill="#0E2038"/>
            <circle cx="298" cy="272" r="22" fill="#0E2038"/>
            <circle cx="190" cy="263" r="8" fill="#FFFFFF"/>
            <circle cx="290" cy="263" r="8" fill="#FFFFFF"/>
            <circle cx="206" cy="281" r="3.6" fill="#7AE0FF"/>
            <circle cx="306" cy="281" r="3.6" fill="#7AE0FF"/>
          </g>

          <!-- Eyes: Pass (^ ^) -->
          <g class="lj-eyes-pass">
            <path d="M178 276 C188 256, 208 256, 218 276" stroke="#0E2038" stroke-width="10" stroke-linecap="round"/>
            <path d="M278 276 C288 256, 308 256, 318 276" stroke="#0E2038" stroke-width="10" stroke-linecap="round"/>
          </g>

          <!-- Eyes: Bug Found (> <) -->
          <g class="lj-eyes-bug">
            <path d="M180 256 L212 272 L180 288" stroke="#0E2038" stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/>
            <path d="M316 256 L284 272 L316 288" stroke="#0E2038" stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/>
          </g>

          <!-- Eyes: Sleep (- -) -->
          <g class="lj-eyes-sleep">
            <path d="M178 274 C188 284, 208 284, 218 274" stroke="#0E2038" stroke-width="8.5" stroke-linecap="round"/>
            <path d="M278 274 C288 284, 308 284, 318 274" stroke="#0E2038" stroke-width="8.5" stroke-linecap="round"/>
          </g>

          <!-- Mouths -->
          <path class="lj-mouth-idle" d="M236 296 Q248 308 260 296" stroke="#0E2038" stroke-width="6.5" stroke-linecap="round"/>
          <ellipse class="lj-mouth-bug" cx="248" cy="303" rx="10" ry="12" fill="#0E2038"/>
          <g class="lj-mouth-sleep">
            <circle cx="248" cy="301" r="6.5" fill="#0E2038"/>
            <g class="lj-sleep-bubble">
              <circle cx="268" cy="296" r="15" fill="#D4F3FF" fill-opacity="0.78" stroke="#22A8F2" stroke-width="3"/>
              <circle cx="263" cy="291" r="4" fill="#FFFFFF" opacity="0.9"/>
            </g>
          </g>

          <!-- Left Chubby Arm -->
          <g class="lj-arm-l">
            <ellipse cx="108" cy="316" rx="34" ry="26" transform="rotate(-24 108 316)" fill="url(#lj-limb)"/>
          </g>

          <!-- Magnifying Loupe -->
          <g class="lj-loupe">
            <circle cx="382" cy="202" r="76" fill="#0A5FA8" opacity=".16" filter="url(#lj-soft)"/>
            <rect x="358" y="254" width="32" height="72" rx="16" transform="rotate(-12 374 290)" fill="url(#lj-handle)"/>
            <circle cx="384" cy="306" r="30" fill="url(#lj-limb)"/>
            <circle cx="390" cy="188" r="78" fill="url(#lj-rim)"/>
            <circle cx="390" cy="188" r="59" fill="#0C72C4" opacity=".18"/>
            <circle cx="390" cy="188" r="56" fill="url(#lj-glass)"/>
            <g transform="translate(362 158) scale(0.56)">
              <path fill="#0090DC" fill-rule="evenodd" d="M90.93,58.25c-.8-1.36-1.24-2.91-1.27-4.49,0-2.93,1.27-4.49,1.27-4.49,0,0,7.16-8.11,7.88-9.15,1.93-2.47,2.27-5.82.9-8.63-.5-1.17-7.07-12.42-7.07-12.42-.9-1.33-2.16-2.38-3.63-3.02-1.49-.58-3.12-.72-4.69-.41-1.3.21-8.92,2.39-10.54,2.86,0,0-2.61.58-5.54-1.38-1.06-.71-1.88-1.73-2.34-2.93,0,0-2.64-8-3.15-9.15-.59-1.39-1.53-2.61-2.73-3.53-1.23-.87-2.67-1.4-4.17-1.52h-13.77c-1.5.13-2.93.65-4.16,1.52-1.2.92-2.14,2.14-2.73,3.54-.52,1.14-3.16,9.15-3.16,9.15-.25.63-.6,1.22-1.04,1.73l27.89,18.55c5.68,3.78,9.15,10.36,9.29,17.6.14,7.28-3.1,14.03-8.66,18.06l-29.03,21.01c.58.69,1.1,1.42,1.55,2.19,0,0,2.64,8,3.15,9.15.59,1.39,1.53,2.61,2.73,3.53h0c1.23.87,2.67,1.39,4.16,1.52h13.78c1.5-.13,2.93-.65,4.16-1.52,1.21-.92,2.15-2.14,2.73-3.54.52-1.14,3.16-9.15,3.16-9.15,0,0,1.29-2.21,2.34-2.93,2.08-1.38,4.17-1.68,5.53-1.38,0,0,9.24,2.65,10.54,2.85,1.57.31,3.19.17,4.69-.4,1.47-.65,2.73-1.69,3.64-3.02l7.06-12.42c1.38-2.81,1.03-6.16-.9-8.63-.72-1.04-6.83-7.95-7.88-9.15Z"/>
              <path fill="#6DBA46" fill-rule="evenodd" d="M51.06,46.61c4.12,2.74,4.22,9.93.19,12.85l-42.16,30.51c-.88.66-1.95,1.03-3.05,1.04-3.15,0-6.04-3.08-6.04-7.4V25.07c0-4.3,2.88-7.4,6.03-7.4,1.03,0,2.02.32,2.87.91l42.16,28.03Z"/>
            </g>
            <path d="M354 160 C364 142 386 134 408 140" stroke="#FFFFFF" stroke-width="8" stroke-linecap="round" opacity=".84"/>
            <!-- Scan Pulse Ring -->
            <circle class="lj-scan-fx" cx="390" cy="188" r="84" stroke="#38BDF8" stroke-width="5" stroke-dasharray="16 10" fill="none"/>
          </g>

          <!-- Action FX Overlays -->
          <g class="lj-bug-fx">
            <path d="M112 108 L138 154 L86 154 Z" fill="#FEF3C7" stroke="#D97706" stroke-width="4.5" stroke-linejoin="round"/>
            <path d="M112 123 V137" stroke="#B45309" stroke-width="5.5" stroke-linecap="round"/>
            <circle cx="112" cy="145" r="3.2" fill="#B45309"/>
          </g>

          <g class="lj-pass-fx">
            <circle cx="106" cy="136" r="24" fill="#DCFCE7" stroke="#22C55E" stroke-width="4"/>
            <path d="M94 136 L103 145 L119 127" stroke="#16A34A" stroke-width="5.5" stroke-linecap="round" stroke-linejoin="round"/>
          </g>

          <g class="lj-sleep-fx">
            <text x="358" y="102" fill="#0EA5E9" font-size="30" font-weight="800">Zzz</text>
          </g>
        </g>
      </svg>
    </div>
  </div>
<script>
  (function () {
    var card = document.getElementById('card');
    var stage = document.getElementById('stage');
    var order = ['idle', 'inspect', 'bug', 'pass', 'sleep'];
    var current = 'idle';
    var timer = 0;

    function setAction(action) {
      current = action;
      card.setAttribute('data-action', action);
    }

    function schedule() {
      window.clearTimeout(timer);
      timer = window.setTimeout(function () {
        var next = order[(order.indexOf(current) + 1) % order.length];
        setAction(next);
        schedule();
      }, 4800);
    }

    stage.addEventListener('click', function () {
      var next = order[(order.indexOf(current) + 1) % order.length];
      setAction(next);
      schedule();
    });

    schedule();
  })();
</script>
</body>
</html>
"""
