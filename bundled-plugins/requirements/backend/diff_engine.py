"""Real line-level and section-level diff engine and change-ratio detector."""

from __future__ import annotations

import difflib
import re
from typing import Any

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
CHANGE_RATIO_NEW_FEATURE_THRESHOLD = 80.0


def _extract_heading_map(text: str) -> dict[str, str]:
    """Map heading title -> body text under that heading for section-level change summary."""
    lines = text.splitlines()
    positions: list[tuple[int, int, str]] = []
    for idx, line in enumerate(lines):
        m = _HEADING_RE.match(line.strip())
        if m:
            positions.append((idx, len(m.group(1)), m.group(2).strip()))

    sections: dict[str, str] = {}
    for i, (start, level, title) in enumerate(positions):
        end = len(lines)
        for next_start, next_level, _ in positions[i + 1 :]:
            if next_level <= level:
                end = next_start
                break
        body = "\n".join(lines[start + 1 : end]).strip()
        key = title
        if key in sections:
            key = f"{title} (#{i + 1})"
        sections[key] = body
    return sections


def compute_text_diff(
    old_text: str,
    new_text: str,
    *,
    max_rows: int = 1600,
) -> dict[str, Any]:
    """Compute real side-by-side + unified diff, change ratio, and section delta."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)

    if not old_lines and not new_lines:
        change_ratio = 0.0
    elif not old_lines or not new_lines:
        change_ratio = 100.0
    else:
        change_ratio = round((1.0 - matcher.ratio()) * 100.0, 1)

    change_kind = "new_feature" if change_ratio > CHANGE_RATIO_NEW_FEATURE_THRESHOLD else "bug_fix"

    added = 0
    removed = 0
    unchanged = 0
    side_by_side: list[dict[str, Any]] = []
    unified: list[dict[str, Any]] = []
    truncated = False

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            unchanged += i2 - i1
            for offset in range(i2 - i1):
                ln_old = i1 + offset + 1
                ln_new = j1 + offset + 1
                txt = old_lines[i1 + offset]
                if len(side_by_side) < max_rows:
                    side_by_side.append(
                        {
                            "leftLineNo": ln_old,
                            "leftText": txt,
                            "rightLineNo": ln_new,
                            "rightText": txt,
                            "kind": "equal",
                        }
                    )
                else:
                    truncated = True
                if len(unified) < max_rows:
                    unified.append(
                        {
                            "oldLineNo": ln_old,
                            "newLineNo": ln_new,
                            "kind": "equal",
                            "text": txt,
                        }
                    )
        elif tag == "delete":
            removed += i2 - i1
            for idx in range(i1, i2):
                txt = old_lines[idx]
                if len(side_by_side) < max_rows:
                    side_by_side.append(
                        {
                            "leftLineNo": idx + 1,
                            "leftText": txt,
                            "rightLineNo": None,
                            "rightText": "",
                            "kind": "delete",
                        }
                    )
                else:
                    truncated = True
                if len(unified) < max_rows:
                    unified.append(
                        {
                            "oldLineNo": idx + 1,
                            "newLineNo": None,
                            "kind": "delete",
                            "text": txt,
                        }
                    )
        elif tag == "insert":
            added += j2 - j1
            for idx in range(j1, j2):
                txt = new_lines[idx]
                if len(side_by_side) < max_rows:
                    side_by_side.append(
                        {
                            "leftLineNo": None,
                            "leftText": "",
                            "rightLineNo": idx + 1,
                            "rightText": txt,
                            "kind": "insert",
                        }
                    )
                else:
                    truncated = True
                if len(unified) < max_rows:
                    unified.append(
                        {
                            "oldLineNo": None,
                            "newLineNo": idx + 1,
                            "kind": "insert",
                            "text": txt,
                        }
                    )
        elif tag == "replace":
            old_span = i2 - i1
            new_span = j2 - j1
            removed += old_span
            added += new_span
            pair_len = max(old_span, new_span)
            for offset in range(pair_len):
                l_idx = i1 + offset if offset < old_span else None
                r_idx = j1 + offset if offset < new_span else None
                if len(side_by_side) < max_rows:
                    side_by_side.append(
                        {
                            "leftLineNo": l_idx + 1 if l_idx is not None else None,
                            "leftText": old_lines[l_idx] if l_idx is not None else "",
                            "rightLineNo": r_idx + 1 if r_idx is not None else None,
                            "rightText": new_lines[r_idx] if r_idx is not None else "",
                            "kind": "replace",
                        }
                    )
                else:
                    truncated = True
            for idx in range(i1, i2):
                if len(unified) < max_rows:
                    unified.append(
                        {
                            "oldLineNo": idx + 1,
                            "newLineNo": None,
                            "kind": "delete",
                            "text": old_lines[idx],
                        }
                    )
            for idx in range(j1, j2):
                if len(unified) < max_rows:
                    unified.append(
                        {
                            "oldLineNo": None,
                            "newLineNo": idx + 1,
                            "kind": "insert",
                            "text": new_lines[idx],
                        }
                    )

    old_secs = _extract_heading_map(old_text)
    new_secs = _extract_heading_map(new_text)
    added_sections = [k for k in new_secs if k not in old_secs]
    removed_sections = [k for k in old_secs if k not in new_secs]
    modified_sections = [k for k in new_secs if k in old_secs and new_secs[k] != old_secs[k]]

    # Compact sample of changed lines for optional AI semantic change summary
    sample_lines: list[str] = []
    for entry in unified:
        if entry["kind"] == "equal":
            continue
        prefix = "+" if entry["kind"] == "insert" else "-"
        sample_lines.append(f"{prefix} {entry['text'][:160]}")
        if len(sample_lines) >= 80:
            break

    return {
        "addedLines": added,
        "removedLines": removed,
        "unchangedLines": unchanged,
        "totalLinesOld": len(old_lines),
        "totalLinesNew": len(new_lines),
        "changeRatio": change_ratio,
        "changeKind": change_kind,
        "suggestedVersionBump": "major" if change_kind == "new_feature" else "minor",
        "sectionChanges": {
            "added": added_sections[:40],
            "removed": removed_sections[:40],
            "modified": modified_sections[:40],
        },
        "sideBySide": side_by_side,
        "unified": unified,
        "truncated": truncated,
        "sampleChangesText": "\n".join(sample_lines),
    }
