"""内置快捷对话形象「盾牌守卫小宝」的自包含 HTML。

由上传的 420px 展示卡片裁成 100% 视口的头像版：保留盾牌机器人的 SVG、
五套动作动画与自动轮播脚本，去掉外框、状态栏与动作按钮，适配 32–120px 的沙箱 iframe。
"""

DEFAULT_GUARD_AVATAR_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>盾牌守卫小宝</title>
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
    border: 1.5px solid rgba(25, 174, 255, 0.24);
    box-shadow: 0 18px 42px -12px rgba(14, 125, 226, 0.14), 0 0 0 4px rgba(224, 242, 254, 0.45);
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
    border: 1px solid rgba(25, 174, 255, 0.2);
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
    background: #19aeff;
    box-shadow: 0 0 0 3px rgba(25, 174, 255, 0.2);
    transition: background 0.25s ease, box-shadow 0.25s ease;
  }

  .card[data-action="pass"] .status-dot {
    background: #22c55e;
    box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.22);
  }
  .card[data-action="guard"] .status-dot {
    background: #0ea5e9;
    box-shadow: 0 0 0 3px rgba(14, 165, 233, 0.28);
  }
  .card[data-action="sprint"] .status-dot {
    background: #f59e0b;
    box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.24);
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
    background: rgba(255, 255, 255, 0.9);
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

  .ground-shadow {
    position: absolute;
    bottom: 8px;
    width: 170px;
    height: 20px;
    border-radius: 50%;
    background: radial-gradient(ellipse at center, rgba(14, 125, 226, 0.18) 0%, rgba(14, 125, 226, 0) 72%);
    transition: transform 0.3s ease, opacity 0.3s ease;
    pointer-events: none;
  }

  svg#bot {
    width: 288px;
    height: 288px;
    overflow: visible;
  }

  /* ---- Base Rig Transforms ---- */
  .sb-bot { transform-origin: 256px 460px; }
  .sb-shield-group { transform-origin: 108px 345px; transition: transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1); }
  .sb-fist-group { transform-origin: 380px 340px; transition: transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1); }
  .sb-foot-l { transform-origin: 185px 440px; }
  .sb-foot-r { transform-origin: 325px 440px; }
  .sb-eyes-idle { transform-origin: 215px 224px; }
  .sb-ray { transform-box: fill-box; transform-origin: 100% 100%; }
  .sb-orb-ring { transform-origin: 268px 44px; }
  .sb-orb-core { transform-origin: 266px 39px; }

  /* Eye state visibility */
  .sb-eyes-pass, .sb-eyes-guard, .sb-eyes-sleep,
  .sb-barrier-fx, .sb-pass-fx, .sb-sleep-fx {
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.2s ease;
  }

  /* ---- 1. IDLE (待机巡检) ---- */
  .card[data-action="idle"] .sb-bot { animation: sbFloat 3.4s ease-in-out infinite; }
  .card[data-action="idle"] .sb-eyes-idle { animation: sbBlink 4.6s ease-in-out infinite; }
  .card[data-action="idle"] .sb-ray { animation: sbSignalIn 2s cubic-bezier(.4,0,.2,1) infinite; }
  .card[data-action="idle"] .sb-ray-3 { animation-delay: 0s; }
  .card[data-action="idle"] .sb-ray-2 { animation-delay: .16s; }
  .card[data-action="idle"] .sb-ray-1 { animation-delay: .32s; }
  .card[data-action="idle"] .sb-orb-ring { animation: sbOrbRing 2s ease-out infinite; }
  .card[data-action="idle"] .sb-orb-core { animation: sbOrbCore 2s ease-in-out infinite; }

  /* ---- 2. GUARD (举盾防御) ---- */
  .card[data-action="guard"] .sb-eyes-idle { opacity: 0; }
  .card[data-action="guard"] .sb-eyes-guard { opacity: 1; }
  .card[data-action="guard"] .sb-bot { animation: sbGuardBrace 1.6s ease-in-out infinite; }
  .card[data-action="guard"] .sb-shield-group {
    transform: translate(34px, -28px) scale(1.16) rotate(-4deg);
  }
  .card[data-action="guard"] .sb-fist-group {
    transform: translate(-10px, -12px) rotate(-14deg);
  }
  .card[data-action="guard"] .sb-barrier-fx {
    opacity: 1;
    animation: sbBarrierPulse 1.4s ease-out infinite;
    transform-origin: 120px 330px;
  }
  .card[data-action="guard"] .sb-ray { animation: sbSignalIn 1.1s ease-in-out infinite; }

  /* ---- 3. PASS (测试通过/欢呼) ---- */
  .card[data-action="pass"] .sb-eyes-idle { opacity: 0; }
  .card[data-action="pass"] .sb-eyes-pass { opacity: 1; }
  .card[data-action="pass"] .sb-bot { animation: sbCheerHop 0.85s cubic-bezier(0.34, 1.56, 0.64, 1) infinite; }
  .card[data-action="pass"] .sb-fist-group {
    animation: sbFistPump 0.85s ease-in-out infinite;
  }
  .card[data-action="pass"] .sb-shield-group {
    transform: translate(-6px, -6px) rotate(4deg);
  }
  .card[data-action="pass"] .sb-pass-fx {
    opacity: 1;
    animation: sbSparkFloat 1.5s ease-in-out infinite;
  }
  .card[data-action="pass"] .ground-shadow {
    animation: sbShadowHop 0.85s ease-in-out infinite;
  }

  /* ---- 4. SPRINT (冲刺执行) ---- */
  .card[data-action="sprint"] .sb-bot {
    animation: sbSprintBob 0.42s ease-in-out infinite;
  }
  .card[data-action="sprint"] .sb-foot-l {
    animation: sbStepL 0.42s linear infinite;
  }
  .card[data-action="sprint"] .sb-foot-r {
    animation: sbStepR 0.42s linear infinite;
  }
  .card[data-action="sprint"] .sb-shield-group {
    transform: translate(-8px, -4px) rotate(8deg);
  }
  .card[data-action="sprint"] .sb-fist-group {
    animation: sbArmSwing 0.42s ease-in-out infinite;
  }
  .card[data-action="sprint"] .sb-ray {
    animation: sbSignalIn 0.65s linear infinite;
  }

  /* ---- 5. SLEEP (休眠充电) ---- */
  .card[data-action="sleep"] .sb-eyes-idle { opacity: 0; }
  .card[data-action="sleep"] .sb-eyes-sleep { opacity: 1; }
  .card[data-action="sleep"] .sb-bot {
    animation: sbSleepBreath 3.6s ease-in-out infinite;
  }
  .card[data-action="sleep"] .sb-shield-group {
    transform: translate(4px, 10px) rotate(-5deg);
  }
  .card[data-action="sleep"] .sb-orb-core {
    animation: sbOrbCore 3.6s ease-in-out infinite;
  }
  .card[data-action="sleep"] .sb-sleep-fx {
    opacity: 1;
    animation: sbZzzFloat 2.6s ease-in-out infinite;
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
    border: 1px solid rgba(25, 174, 255, 0.22);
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

  @keyframes sbFloat { 0%, 100% { transform: translateY(0); } 50% { transform: translateY(-6px); } }
  @keyframes sbBlink { 0%, 92%, 100% { transform: scaleY(1); } 96% { transform: scaleY(.08); } }
  @keyframes sbSignalIn {
    0% { opacity: 1; transform: translate(0,0) scale(1); }
    22% { opacity: .16; transform: translate(-5px,-4px) scale(.84); }
    46% { opacity: 1; transform: translate(5px,4px) scale(1.08); }
    68%, 100% { opacity: .92; transform: translate(0,0) scale(1); }
  }
  @keyframes sbOrbRing {
    0%, 44% { opacity: 0; transform: scale(.94); }
    58% { opacity: .78; transform: scale(1.08); }
    82%, 100% { opacity: 0; transform: scale(1.13); }
  }
  @keyframes sbOrbCore {
    0%, 44%, 86%, 100% { opacity: .72; transform: scale(1); }
    60% { opacity: 1; transform: scale(1.22); }
  }
  @keyframes sbGuardBrace {
    0%, 100% { transform: translateY(0) scale(1, 1); }
    50% { transform: translateY(4px) scale(1.02, 0.97); }
  }
  @keyframes sbBarrierPulse {
    0% { transform: scale(0.9); opacity: 0.75; }
    100% { transform: scale(1.22); opacity: 0; }
  }
  @keyframes sbCheerHop {
    0%, 100% { transform: translateY(0) scale(1.02, 0.97); }
    45% { transform: translateY(-18px) scale(0.98, 1.03); }
  }
  @keyframes sbShadowHop {
    0%, 100% { transform: scaleX(1); opacity: 0.9; }
    45% { transform: scaleX(0.76); opacity: 0.45; }
  }
  @keyframes sbFistPump {
    0%, 100% { transform: translate(0, -10px) rotate(-18deg); }
    45% { transform: translate(6px, -36px) rotate(-32deg); }
  }
  @keyframes sbSparkFloat {
    0%, 100% { transform: translateY(2px) scale(0.95); opacity: 0.85; }
    50% { transform: translateY(-6px) scale(1.08); opacity: 1; }
  }
  @keyframes sbSprintBob {
    0%, 100% { transform: translateY(0) rotate(-6deg); }
    50% { transform: translateY(-7px) rotate(-4deg); }
  }
  @keyframes sbStepL {
    0%, 100% { transform: translate(0, 0) rotate(0deg); }
    50% { transform: translate(-14px, -16px) rotate(14deg); }
  }
  @keyframes sbStepR {
    0%, 100% { transform: translate(12px, -14px) rotate(-14deg); }
    50% { transform: translate(-6px, 2px) rotate(6deg); }
  }
  @keyframes sbArmSwing {
    0%, 100% { transform: translate(-8px, -4px) rotate(10deg); }
    50% { transform: translate(10px, -12px) rotate(-16deg); }
  }
  @keyframes sbSleepBreath {
    0%, 100% { transform: translateY(8px) scale(1.02, 0.97); }
    50% { transform: translateY(10px) scale(1.04, 0.95); }
  }
  @keyframes sbZzzFloat {
    0% { transform: translate(0, 10px) scale(0.85); opacity: 0; }
    40% { opacity: 1; }
    100% { transform: translate(14px, -16px) scale(1.1); opacity: 0; }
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
  svg#bot {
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
    <div class="stage" id="stage" title="盾牌守卫小宝">
      <svg id="bot" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" fill="none" role="img" aria-label="盾牌守卫小宝">
        <defs>
          <radialGradient id="sb-orb" cx="48%" cy="38%" r="56%" fx="48%" fy="34%">
            <stop offset="0%" stop-color="#B8FFFF"/>
            <stop offset="28%" stop-color="#60EAFF"/>
            <stop offset="65%" stop-color="#19AEFF"/>
            <stop offset="100%" stop-color="#0584E8"/>
          </radialGradient>
          <linearGradient id="sb-collar" x1="202" y1="90" x2="334" y2="120" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#58D9FF"/>
            <stop offset="48%" stop-color="#1EADFF"/>
            <stop offset="100%" stop-color="#0D87E8"/>
          </linearGradient>
          <radialGradient id="sb-body" cx="38%" cy="34%" r="68%">
            <stop offset="0%" stop-color="#FFFFFF"/>
            <stop offset="66%" stop-color="#FFFFFF"/>
            <stop offset="86%" stop-color="#E7F3FF"/>
            <stop offset="100%" stop-color="#C0DFFA"/>
          </radialGradient>
          <linearGradient id="sb-belly-shade" x1="220" y1="300" x2="350" y2="452" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#D9ECFF" stop-opacity="0"/>
            <stop offset="42%" stop-color="#CCE5FF" stop-opacity=".62"/>
            <stop offset="100%" stop-color="#9FCBF7" stop-opacity=".95"/>
          </linearGradient>
          <linearGradient id="sb-visor" x1="120" y1="156" x2="360" y2="282" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#063B74"/>
            <stop offset="52%" stop-color="#033166"/>
            <stop offset="100%" stop-color="#022857"/>
          </linearGradient>
          <linearGradient id="sb-ear-r" x1="418" y1="176" x2="462" y2="306" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#56DCFF"/>
            <stop offset="50%" stop-color="#19AEFF"/>
            <stop offset="100%" stop-color="#0A84E6"/>
          </linearGradient>
          <linearGradient id="sb-ear-l" x1="80" y1="184" x2="114" y2="236" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#94F1FF"/>
            <stop offset="60%" stop-color="#2BB9FF"/>
            <stop offset="100%" stop-color="#0A84E6"/>
          </linearGradient>
          <linearGradient id="sb-foot" x1="160" y1="406" x2="390" y2="496" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#168EEF"/>
            <stop offset="55%" stop-color="#0E7DE2"/>
            <stop offset="100%" stop-color="#0A6BD0"/>
          </linearGradient>
          <radialGradient id="sb-fist" cx="38%" cy="30%" r="68%">
            <stop offset="0%" stop-color="#FFFFFF"/>
            <stop offset="64%" stop-color="#F7FBFF"/>
            <stop offset="100%" stop-color="#BBDDFC"/>
          </radialGradient>
          <linearGradient id="sb-sh-rim" x1="34" y1="226" x2="188" y2="458" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#FFFFFF"/>
            <stop offset="58%" stop-color="#ECF6FF"/>
            <stop offset="100%" stop-color="#C2DFFA"/>
          </linearGradient>
          <linearGradient id="sb-sh-side" x1="158" y1="260" x2="182" y2="458" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#D8ECFF"/>
            <stop offset="46%" stop-color="#9AC8F5"/>
            <stop offset="100%" stop-color="#69A7E6"/>
          </linearGradient>
          <linearGradient id="sb-sh-left" x1="42" y1="258" x2="112" y2="444" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#2EC2FF"/>
            <stop offset="55%" stop-color="#149FF7"/>
            <stop offset="100%" stop-color="#0A82E2"/>
          </linearGradient>
          <linearGradient id="sb-sh-right" x1="94" y1="258" x2="162" y2="444" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#58D8FF"/>
            <stop offset="50%" stop-color="#1EB4FF"/>
            <stop offset="100%" stop-color="#0E8EEB"/>
          </linearGradient>
          <linearGradient id="sb-wtg1" x1="28" y1="8" x2="96" y2="104" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#FFFFFF"/>
            <stop offset="68%" stop-color="#F2FAFF"/>
            <stop offset="100%" stop-color="#D6EFFF"/>
          </linearGradient>
          <linearGradient id="sb-wtg2" x1="2" y1="18" x2="54" y2="86" gradientUnits="userSpaceOnUse">
            <stop offset="0%" stop-color="#D7FF6E"/>
            <stop offset="48%" stop-color="#8CE84B"/>
            <stop offset="100%" stop-color="#58C43C"/>
          </linearGradient>
        </defs>

        <g class="sb-bot">
          <!-- Signal Rays -->
          <g class="sb-rays" fill="#18B3FF">
            <path class="sb-ray sb-ray-1" d="M85 84 C84 81 86 78 89 77 L96 75 C99 74 102 76 103 79 L111 107 C111.6 109.5 110 111.5 107.6 111.8 L103.5 112.2 C101.4 112.4 99.6 111 98.8 109 Z"/>
            <path class="sb-ray sb-ray-2" d="M64 102 C62 100 62.5 96.8 64.8 94.8 L69.8 90.8 C72 89 75.2 89.2 77 91.5 L96.2 114.5 C97.8 116.4 97.2 119.2 95 120.2 L91.8 121.6 C89.8 122.4 87.5 121.8 86 120.2 Z"/>
            <path class="sb-ray sb-ray-3" d="M53 125 C52 122.5 53.2 119.4 55.8 118.4 L60 116.8 C62.4 115.8 65.2 116.4 67.4 117.6 L89.5 128.4 C91.8 129.6 92.2 132.5 90.4 134.2 L87.8 136.4 C86 137.8 83.4 138 81 137.4 L56.5 131.6 C54 131 52.6 128 53 125 Z"/>
          </g>

          <!-- Left Ear Pod -->
          <path d="M138 175 C106 184 85 206 83 230 C82 241 90 246 102 244 L132 238 Z" fill="url(#sb-ear-l)"/>

          <!-- Left Foot -->
          <g class="sb-foot-l">
            <path d="M126 420 L138 476 C141 486 150 492 162 493 L206 494 C216 494 224 487 228 476 L239 448 C206 444 166 433 126 420 Z" fill="url(#sb-foot)"/>
          </g>

          <!-- Right Foot -->
          <g class="sb-foot-r">
            <path d="M262 444 C264 420 292 408 330 410 C366 412 388 436 392 468 C394 484 388 494 374 496 L310 496 C296 496 286 488 278 474 Z" fill="url(#sb-foot)"/>
          </g>

          <!-- Main Body -->
          <path d="M266 96 C362 96 436 160 440 258 C444 360 388 456 268 458 C154 460 98 386 98 282 C98 172 166 96 266 96 Z" fill="url(#sb-body)" stroke="#1878DB" stroke-width="2.4"/>
          <path d="M402 152 C424 182 436 220 437 262 C434 224 418 188 394 160 Z" fill="#DDF0FF" opacity=".75"/>
          <path d="M428 242 C434 340 382 446 266 452 C194 456 142 424 116 376 C154 414 218 426 276 420 C354 412 402 346 414 264 Z" fill="url(#sb-belly-shade)"/>
          <path d="M148 260 C186 278 214 316 206 382 C202 414 182 436 164 448 C144 434 128 410 120 384 Z" fill="#99C7F5" opacity=".46"/>

          <!-- Antenna & Orb -->
          <ellipse cx="268" cy="105" rx="66" ry="15.5" fill="url(#sb-collar)"/>
          <path d="M204 103 C222 118 314 118 332 103 C326 116 298 122 268 122 C238 122 210 116 204 103 Z" fill="#0B7EE0" opacity=".82"/>
          <ellipse cx="268" cy="96.5" rx="25" ry="6.2" fill="#074488"/>
          <rect x="260" y="70" width="16" height="29" rx="5" fill="#0C7CE0"/>
          <path d="M260 76 H276 V84 C272 86 264 86 260 84 Z" fill="#06458A" opacity=".58"/>
          <circle class="sb-orb-ring" cx="268" cy="44" r="39.5" fill="none" stroke="#62EBFF" stroke-width="5"/>
          <circle cx="268" cy="44" r="39.5" fill="url(#sb-orb)"/>
          <circle class="sb-orb-core" cx="266" cy="39" r="20" fill="#C4FFFF" opacity=".76"/>
          <ellipse cx="262" cy="31" rx="11" ry="7" transform="rotate(-15 262 31)" fill="#FFFFFF" opacity=".62"/>

          <!-- Visor -->
          <path d="M172 156 C222 155 290 158 334 169 C360 176 373 200 370 232 C367 264 349 284 320 286 C264 280 202 276 144 278 C119 278 109 261 111 233 C113 197 136 157 172 156 Z" fill="#D1E7FD" opacity=".82"/>
          <path d="M174 162 C222 161 288 164 330 175 C354 181 366 203 363 232 C360 260 343 279 316 281 C262 274 204 270 148 272 C125 272 117 257 119 231 C121 199 142 163 174 162 Z" fill="url(#sb-visor)"/>

          <!-- Eyes: Idle -->
          <g class="sb-eyes-idle" id="eyesIdle">
            <ellipse cx="163" cy="222" rx="15.5" ry="28.5" transform="rotate(7 163 222)" fill="#FFFFFF"/>
            <ellipse cx="268" cy="226" rx="19.5" ry="30" transform="rotate(6 268 226)" fill="#FFFFFF"/>
          </g>

          <!-- Eyes: Pass (^ ^) -->
          <g class="sb-eyes-pass">
            <path d="M144 226 C152 204, 174 204, 184 228" stroke="#6EE7B7" stroke-width="11" stroke-linecap="round"/>
            <path d="M244 229 C254 204, 280 206, 290 231" stroke="#6EE7B7" stroke-width="11" stroke-linecap="round"/>
          </g>

          <!-- Eyes: Guard (> < Determined) -->
          <g class="sb-eyes-guard">
            <path d="M148 206 L180 222 L148 238" stroke="#60EAFF" stroke-width="11" stroke-linecap="round" stroke-linejoin="round"/>
            <path d="M286 208 L250 224 L286 240" stroke="#60EAFF" stroke-width="11" stroke-linecap="round" stroke-linejoin="round"/>
          </g>

          <!-- Eyes: Sleep (- -) -->
          <g class="sb-eyes-sleep">
            <path d="M146 226 C156 236, 172 236, 182 226" stroke="#93C5FD" stroke-width="9" stroke-linecap="round"/>
            <path d="M248 229 C259 239, 277 239, 288 229" stroke="#93C5FD" stroke-width="9" stroke-linecap="round"/>
          </g>

          <!-- Right Ear Pod -->
          <path d="M428 176 C462 184 480 218 478 256 C476 288 456 308 424 312 C410 314 399 296 398 268 C396 224 406 173 428 176 Z" fill="url(#sb-ear-r)"/>
          <path d="M428 176 C406 173 396 224 398 268 C399 296 410 314 424 312" fill="none" stroke="#0C6FD4" stroke-width="2.8" stroke-linecap="round"/>
          <path d="M424 180 C442 184 458 196 466 212 C452 200 436 196 420 196 Z" fill="#9BF0FF" opacity=".48"/>
          <path d="M402 264 C416 288 444 294 472 276 C464 298 446 310 424 311 C410 312 400 294 402 264 Z" fill="#097AE0" opacity=".76"/>

          <!-- Right Shoulder & Fist -->
          <g class="sb-fist-group">
            <path d="M352 382 C334 362 340 328 364 314 C388 300 422 310 436 334 C444 348 444 364 436 376 Z" fill="url(#sb-foot)"/>
            <path d="M354 332 C372 314 400 314 420 326 C402 322 378 326 360 340 Z" fill="#5EDBFF" opacity=".48"/>
            <circle cx="402" cy="382" r="55" fill="url(#sb-fist)" stroke="#1475D8" stroke-width="2.4"/>
            <path d="M354 404 C376 422 414 422 444 398 C432 424 408 436 384 434 C368 432 358 420 354 404 Z" fill="#B5D8FA" opacity=".78"/>
          </g>

          <!-- Shield Group -->
          <g class="sb-shield-group">
            <path d="M96 228 L186 270 C192 273 196 280 196 288 L195 348 C194 402 166 446 122 467 L106 469 L96 228 Z" fill="url(#sb-sh-side)"/>
            <path d="M188 286 L195 288 L194 348 C193 402 165 446 122 467 L110 468 C154 446 184 402 187 348 Z" fill="#2A8AE8" opacity=".45"/>
            <path d="M90 228 L168 272 C173 275 176 281 176 288 L175 348 C174 402 146 448 106 469 C66 442 34 394 32 332 L32 272 C32 266 35 261 40 258 Z" fill="url(#sb-sh-rim)"/>
            <path d="M90 228 L40 258 C35 261 32 266 32 272 L32 332 C34 394 66 442 106 469" fill="none" stroke="#1473D6" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>
            <path d="M91 252 L46 278 L47 332 C49 382 72 422 104 446 L98 254 Z" fill="url(#sb-sh-left)"/>
            <path d="M91 252 L158 289 L157 346 C156 392 134 429 104 446 L91 252 Z" fill="url(#sb-sh-right)"/>
            <path d="M91 252 L158 289 L157 346 C156 392 134 429 104 446 C72 422 49 382 47 332 L46 278 Z" fill="none" stroke="#0C7CE0" stroke-width="2.4" stroke-linejoin="round"/>
            <path d="M54 282 L91 261 L150 294" fill="none" stroke="#8CF0FF" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round" opacity=".76"/>
            <g transform="translate(70 300) skewY(11) scale(0.60 0.66)">
              <g transform="translate(3 5)" opacity=".28" fill="#054C9C">
                <path fill-rule="evenodd" d="M90.93,58.25c-.8-1.36-1.24-2.91-1.27-4.49,0-2.93,1.27-4.49,1.27-4.49,0,0,7.16-8.11,7.88-9.15,1.93-2.47,2.27-5.82.9-8.63-.5-1.17-7.07-12.42-7.07-12.42-.9-1.33-2.16-2.38-3.63-3.02-1.49-.58-3.12-.72-4.69-.41-1.3.21-8.92,2.39-10.54,2.86,0,0-2.61.58-5.54-1.38-1.06-.71-1.88-1.73-2.34-2.93,0,0-2.64-8-3.15-9.15-.59-1.39-1.53-2.61-2.73-3.53-1.23-.87-2.67-1.4-4.17-1.52h-13.77c-1.5.13-2.93.65-4.16,1.52-1.2.92-2.14,2.14-2.73,3.54-.52,1.14-3.16,9.15-3.16,9.15-.25.63-.6,1.22-1.04,1.73l27.89,18.55c5.68,3.78,9.15,10.36,9.29,17.6.14,7.28-3.1,14.03-8.66,18.06l-29.03,21.01c.58.69,1.1,1.42,1.55,2.19,0,0,2.64,8,3.15,9.15.59,1.39,1.53,2.61,2.73,3.53h0c1.23.87,2.67,1.39,4.16,1.52h13.78c1.5-.13,2.93-.65,4.16-1.52,1.21-.92,2.15-2.14,2.73-3.54.52-1.14,3.16-9.15,3.16-9.15,0,0,1.29-2.21,2.34-2.93,2.08-1.38,4.17-1.68,5.53-1.38,0,0,9.24,2.65,10.54,2.85,1.57.31,3.19.17,4.69-.4,1.47-.65,2.73-1.69,3.64-3.02l7.06-12.42c1.38-2.81,1.03-6.16-.9-8.63-.72-1.04-6.83-7.95-7.88-9.15Z"/>
                <path fill-rule="evenodd" d="M51.06,46.61c4.12,2.74,4.22,9.93.19,12.85l-42.16,30.51c-.88.66-1.95,1.03-3.05,1.04-3.15,0-6.04-3.08-6.04-7.4V25.07c0-4.3,2.88-7.4,6.03-7.4,1.03,0,2.02.32,2.87.91l42.16,28.03Z"/>
              </g>
              <path fill="url(#sb-wtg1)" fill-rule="evenodd" d="M90.93,58.25c-.8-1.36-1.24-2.91-1.27-4.49,0-2.93,1.27-4.49,1.27-4.49,0,0,7.16-8.11,7.88-9.15,1.93-2.47,2.27-5.82.9-8.63-.5-1.17-7.07-12.42-7.07-12.42-.9-1.33-2.16-2.38-3.63-3.02-1.49-.58-3.12-.72-4.69-.41-1.3.21-8.92,2.39-10.54,2.86,0,0-2.61.58-5.54-1.38-1.06-.71-1.88-1.73-2.34-2.93,0,0-2.64-8-3.15-9.15-.59-1.39-1.53-2.61-2.73-3.53-1.23-.87-2.67-1.4-4.17-1.52h-13.77c-1.5.13-2.93.65-4.16,1.52-1.2.92-2.14,2.14-2.73,3.54-.52,1.14-3.16,9.15-3.16,9.15-.25.63-.6,1.22-1.04,1.73l27.89,18.55c5.68,3.78,9.15,10.36,9.29,17.6.14,7.28-3.1,14.03-8.66,18.06l-29.03,21.01c.58.69,1.1,1.42,1.55,2.19,0,0,2.64,8,3.15,9.15.59,1.39,1.53,2.61,2.73,3.53h0c1.23.87,2.67,1.39,4.16,1.52h13.78c1.5-.13,2.93-.65,4.16-1.52,1.21-.92,2.15-2.14,2.73-3.54.52-1.14,3.16-9.15,3.16-9.15,0,0,1.29-2.21,2.34-2.93,2.08-1.38,4.17-1.68,5.53-1.38,0,0,9.24,2.65,10.54,2.85,1.57.31,3.19.17,4.69-.4,1.47-.65,2.73-1.69,3.64-3.02l7.06-12.42c1.38-2.81,1.03-6.16-.9-8.63-.72-1.04-6.83-7.95-7.88-9.15Z"/>
              <path fill="url(#sb-wtg2)" fill-rule="evenodd" d="M51.06,46.61c4.12,2.74,4.22,9.93.19,12.85l-42.16,30.51c-.88.66-1.95,1.03-3.05,1.04-3.15,0-6.04-3.08-6.04-7.4V25.07c0-4.3,2.88-7.4,6.03-7.4,1.03,0,2.02.32,2.87.91l42.16,28.03Z"/>
            </g>
          </g>

          <!-- Action FX Overlays -->
          <g class="sb-barrier-fx">
            <circle cx="120" cy="330" r="120" stroke="#38BDF8" stroke-width="5" stroke-dasharray="18 12" fill="none"/>
          </g>

          <g class="sb-pass-fx">
            <circle cx="430" cy="115" r="24" fill="#DCFCE7" stroke="#22C55E" stroke-width="4"/>
            <path d="M418 115 L427 124 L443 106" stroke="#16A34A" stroke-width="5.5" stroke-linecap="round" stroke-linejoin="round"/>
          </g>

          <g class="sb-sleep-fx">
            <text x="382" y="106" fill="#0EA5E9" font-size="30" font-weight="800">Zzz</text>
          </g>
        </g>
      </svg>
    </div>
  </div>
<script>
  (function () {
    var card = document.getElementById('card');
    var stage = document.getElementById('stage');
    var order = ['idle', 'guard', 'pass', 'sprint', 'sleep'];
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
