import { useTheme } from '../../../../host';
import { ALL_REASONING_LEVELS, levelLabel } from './ModelConfigApi';
import { MODEL_EDITOR_COPY } from './ModelConfigEditorCopy';
import { AppCheckMark } from '../../../../components';
import { Checkbox, Select } from 'antd';


export interface ModelConfigLevelPickerProps {
  /** 当前模型已出现过的自定义档位（会与标准 7 档合并展示，避免历史档位丢失）。 */
  extraOptions?: string[];
  selected: string[];
  defaultLevel: string;
  highlighted?: boolean;
  onToggle: (level: string) => void;
  onChangeDefault: (level: string) => void;
}

/** 推理档位勾选 + 默认档位：头部同行右置默认档位，下方 7 档等宽铺满，视觉整齐无空洞。 */
export function ModelConfigLevelPicker(props: ModelConfigLevelPickerProps) {
  const { extraOptions = [], selected, defaultLevel, highlighted = false, onToggle, onChangeDefault } = props;
  const { language } = useTheme();
  const copy = MODEL_EDITOR_COPY[language] ?? MODEL_EDITOR_COPY.zh;

  const allLevels = [...ALL_REASONING_LEVELS];
  for (const lvl of [...extraOptions, ...selected]) {
    if (lvl && !allLevels.includes(lvl)) allLevels.push(lvl);
  }

  return (
    <div
      className={highlighted ? 'field col-span-2 mcfg-levels-field is-autofilled' : 'field col-span-2 mcfg-levels-field'}
      id="mcfg-levels"
      tabIndex={-1}
      data-autofilled={highlighted ? 'true' : undefined}
    >
      <div className="mcfg-levels-head">
        <span className="field-label">{copy.reasoningLevels}</span>
        <div className="mcfg-level-default">
          <label className="mcfg-level-default-label" htmlFor="mcfg-default-level">
            {copy.defaultLevel}
          </label>
          <div className="mcfg-level-default-wrap">
            <Select
              className="select mcfg-level-default-select"
              id="mcfg-default-level"
              aria-label={copy.defaultLevelAria}
              value={defaultLevel}
              onChange={(value) => onChangeDefault(value)}
              disabled={!selected.length}
            >
              {selected.map((level) => (
                <Select.Option key={level} value={level}>
                  {levelLabel(level, language)}
                </Select.Option>
              ))}
            </Select>
          </div>
        </div>
      </div>

      <div className="mcfg-level-grid" role="group" aria-label={copy.reasoningLevels}>
        {allLevels.map((level) => {
          const active = selected.includes(level);
          return (
            <label key={level} className={active ? 'mcfg-level-chip is-on' : 'mcfg-level-chip'}>
              <Checkbox

                className="mcfg-sr-only"
                checked={active}
                onChange={() => onToggle(level)}
              />
              {active ? <AppCheckMark size={13} className="mcfg-chip-check" /> : null}
              <span>{levelLabel(level, language)}</span>
            </label>
          );
        })}
      </div>
    </div>
  );
}
