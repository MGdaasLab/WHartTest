import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const css = readFileSync(join(webRoot, "src/styles/_theme.scss"), "utf8");
const firstStart = css.indexOf("/* ---------- 8. Tags / status / priority ---------- */");
const firstEnd = css.indexOf("/* ---------- 10. Tabs ---------- */", firstStart);
const secondStart = css.indexOf("/* ---------- 9. 标签与状态（设计稿 5px 紧凑圆角） ---------- */", firstEnd);
const secondEnd = css.indexOf("/* ---------- 10. 工具栏与表单控件（6px 圆角 + 品牌青色聚焦） ---------- */", secondStart);
assert.ok(firstStart >= 0 && firstEnd > firstStart, "global tag section is missing");
assert.ok(secondStart >= 0 && secondEnd > secondStart, "legacy global tag section is missing");
const tagCss = css.slice(firstStart, firstEnd) + css.slice(secondStart, secondEnd);

function blocks(selector: string): string[] {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return [...tagCss.matchAll(new RegExp(`${escaped}\\s*\\{([^}]*)\\}`, "g"))].map((match) => match[1]);
}

test("global colored tags and statuses use a 10% type-color mix (D33)", () => {
  const variants: Record<string, string> = {
    accent: "--accent",
    success: "--success",
    warning: "--warning",
    danger: "--danger",
    purple: "--purple",
    cyan: "--cyan",
    indigo: "--indigo",
  };

  for (const [variant, token] of Object.entries(variants)) {
    const selectors = blocks(`.tag--${variant}`);
    assert.ok(selectors.length > 0, `.tag--${variant} is missing`);
    for (const block of selectors) {
      assert.match(
        block,
        new RegExp(`background:\\s*color-mix\\(in srgb, var\\(${token}\\) 10%, transparent\\);`),
        `.tag--${variant} must use ${token} at 10%`,
      );
    }
  }

  for (const variant of ["success", "warning", "danger", "accent", "purple"]) {
    const selectors = blocks(`.status--${variant}`);
    assert.ok(selectors.length > 0, `.status--${variant} is missing`);
    for (const block of selectors) {
      assert.match(
        block,
        new RegExp(`background:\\s*color-mix\\(in srgb, var\\(--${variant}\\) 10%, transparent\\);`),
        `.status--${variant} must use its type color at 10%`,
      );
    }
  }
});

test("AntD semantic tag presets inherit the same 10% type-color background", () => {
  const presets: Record<string, string> = {
    success: "--success",
    processing: "--accent",
    warning: "--warning",
    error: "--danger",
  };
  for (const [preset, token] of Object.entries(presets)) {
    const selector = `body .ant-tag.ant-tag-${preset}:not(.ant-tag-disabled)`;
    const blocks = [...tagCss.matchAll(new RegExp(`${selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\s*\\{([^}]*)\\}`, "g"))].map((match) => match[1]);
    assert.equal(blocks.length, 1, `expected exactly one AntD ${preset} override`);
    assert.match(blocks[0], new RegExp(`background:\\s*color-mix\\(in srgb, var\\(${token}\\) 10%, transparent\\);`));
  }
});

test("neutral and outlined tag states keep their existing backgrounds", () => {
  assert.match(tagCss, /\.tag--outline\s*\{[^}]*background:\s*transparent;/s);
  assert.match(tagCss, /\.status\.ant-tag\.status--default\s*\{[^}]*background:\s*var\(--surface-soft\);/s);
  assert.match(tagCss, /\.status\.ant-tag\.status--idle\s*\{[^}]*background:\s*var\(--surface-soft\);/s);
  assert.equal(blocks(".tag--outline").some((block) => block.includes("color-mix")), false);
});

test("the status dot halo remains 15% while tag backgrounds move to 10%", () => {
  assert.match(css, /\.status::before\s*\{[^}]*box-shadow:\s*0 0 0 2px\s+color-mix\(in srgb, currentColor 15%, transparent\);/s);
  assert.match(css, /\.status--xs::before\s*\{[^}]*box-shadow:\s*0 0 0 1\.5px\s+color-mix\(in srgb, currentColor 15%, transparent\);/s);
});
