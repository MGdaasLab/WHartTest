/**
 * 数据模型引用（闭环）的纯函数层：接口字段行的 ``modelId`` → 文档视图的按需展开、
 * 调试台的请求体示例生成。不碰 React / 桥 / i18n——展开与生成只吃 (rows, modelMap)，
 * 环保护（模型互相引用）沿路径断链，深度与列表预算对齐后端展开上限。
 */

/** ``models/list`` 的 brief 行里引用下拉要用的两列（id / name）。 */
export interface ApiModelBrief {
  id: string;
  name: string;
}

/** ``models/expand`` 返回的模型行：展开只消费 id / name / fields。 */
export interface ApiModelRow {
  id?: unknown;
  name?: unknown;
  fields?: unknown;
  [key: string]: unknown;
}

/** One raw doc row as stored on the API (``modelId`` present only when referenced). */
export interface ApiDocFieldRow {
  name?: unknown;
  type?: unknown;
  required?: unknown;
  description?: unknown;
  modelId?: unknown;
  [key: string]: unknown;
}

/** 展开后的展示行：模型字段派生行带深度 / 派生标记，文档表格据此缩进、编辑态不渲染。 */
export interface ApiDocDisplayRow {
  name: string;
  type: string;
  required: boolean;
  description: string;
  modelId: string;
  /** 引用行解析到的模型名（模型缺失时为空串，展示降级为内联类型文本）。 */
  refName: string;
  /** 缩进层级：引用行 0，其模型字段 1、更深 2…… */
  depth: number;
  /** true = 由引用模型展开出的派生行（只读展示，不是接口自己的字段行）。 */
  refChild: boolean;
}

const MAX_EXPAND_DEPTH = 8;

export function asText(value: unknown): string {
  return typeof value === 'string' ? value : value === null || value === undefined ? '' : String(value);
}

function rowsOf(raw: unknown): ApiDocFieldRow[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((row): row is ApiDocFieldRow => Boolean(row) && typeof row === 'object');
}

function modelMapOf(map: Record<string, ApiModelRow> | null | undefined): Record<string, ApiModelRow> {
  return map && typeof map === 'object' ? map : {};
}

function modelOf(map: Record<string, ApiModelRow>, modelId: string): ApiModelRow | undefined {
  const key = modelId.trim();
  if (!key) return undefined;
  const model = map[key];
  return model && typeof model === 'object' ? model : undefined;
}

function refChildRows(model: ApiModelRow): ApiDocFieldRow[] {
  return rowsOf(model.fields);
}

/** 接口字段行里出现的全部 modelId（去重保序）——调试台拿它一次 models/expand 取齐。 */
export function collectModelIds(rows: unknown): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const row of rowsOf(rows)) {
    const modelId = asText(row.modelId).trim();
    if (modelId && !seen.has(modelId)) {
      seen.add(modelId);
      out.push(modelId);
    }
  }
  return out;
}

function expandRowsNested(
  rows: ApiDocFieldRow[],
  map: Record<string, ApiModelRow>,
  depth: number,
  seen: ReadonlySet<string>,
  out: ApiDocDisplayRow[],
): void {
  for (const row of rows) {
    const name = asText(row.name).trim();
    const modelId = asText(row.modelId).trim();
    const model = modelOf(map, modelId);
    const refName = model ? asText(model.name).trim() : '';
    out.push({
      name,
      type: asText(row.type).trim(),
      required: Boolean(row.required),
      description: asText(row.description),
      modelId: refName ? modelId : '',
      refName,
      depth,
      refChild: depth > 0,
    });
    // 引用展开：模型字段缩进一层跟在行后。沿路径 seen 断环（互相引用的模型到此打住），
    // 深度上限兜底；模型缺失（未导入 / 已被硬删的脏数据）时行保持原样、不派生子行。
    if (!model || refChildRows(model).length === 0) continue;
    if (depth >= MAX_EXPAND_DEPTH || seen.has(modelId)) continue;
    const nextSeen = new Set(seen);
    nextSeen.add(modelId);
    expandRowsNested(refChildRows(model), map, depth + 1, nextSeen, out);
  }
}

/** 文档表格的展示行序列：引用行就地展开所引模型的字段（缩进、只读），环保护 + 深度上限。 */
export function expandDocFieldRows(
  rows: unknown,
  modelMap: Record<string, ApiModelRow> | null | undefined,
): ApiDocDisplayRow[] {
  const map = modelMapOf(modelMap);
  const out: ApiDocDisplayRow[] = [];
  expandRowsNested(
    rowsOf(rows).filter((row) => asText(row.name).trim()),
    map,
    0,
    new Set<string>(),
    out,
  );
  return out;
}

function exampleValueForType(type: string): unknown {
  const kind = type.trim();
  if (kind === 'integer' || kind === 'number') return 0;
  if (kind === 'boolean') return false;
  if (kind === 'file') return 'file.bin';
  const inner = /^array<(.+)>$/.exec(kind);
  if (kind === 'array' || inner) return [inner ? exampleValueForType(inner[1]) : ''];
  if (kind === 'object') return {};
  return '';
}

/** 逐行装配一个对象：导入的平铺行用点路径嵌套（``category.id`` / ``tags[].id``），
 * 引用行展开成所引模型的对象（沿路径断环）。 */
function objectFromRows(
  rows: ApiDocFieldRow[],
  map: Record<string, ApiModelRow>,
  seen: ReadonlySet<string>,
): Record<string, unknown> {
  const root: Record<string, unknown> = {};
  for (const row of rows) {
    const name = asText(row.name).trim();
    if (!name) continue;
    const modelId = asText(row.modelId).trim();
    const model = modelOf(map, modelId);
    const segments = name.split('.').map((segment) => segment.trim()).filter(Boolean);
    if (!segments.length) continue;
    // 值：引用模型 → 模型对象（断环 / 深度兜底）；否则按类型给最小占位值。
    let value: unknown;
    if (model && !seen.has(modelId)) {
      const nextSeen = new Set(seen);
      nextSeen.add(modelId);
      value = objectFromRows(refChildRows(model), map, nextSeen);
    } else {
      value = exampleValueForType(asText(row.type));
    }
    // 逐段下钻：``[]`` 段是数组（一个占位元素），其余段是对象键。
    let cursor: Record<string, unknown> | unknown[] = root;
    for (let i = 0; i < segments.length; i += 1) {
      const rawSegment = segments[i];
      const isArray = rawSegment.endsWith('[]');
      const key = isArray ? rawSegment.slice(0, -2) : rawSegment;
      const last = i === segments.length - 1;
      if (Array.isArray(cursor)) {
        // 数组游标：落进它的首个元素（没有就造一个对象）。
        if (!cursor.length || typeof cursor[0] !== 'object' || cursor[0] === null) cursor[0] = {};
        cursor = cursor[0] as Record<string, unknown>;
      }
      const holder = cursor as Record<string, unknown>;
      if (last) {
        const wrapped = isArray && !Array.isArray(value) ? [value] : value;
        // 空对象占位不覆盖同路径已装配出的嵌套结构（父子行乱序时后到的壳让位）。
        const existing = holder[key];
        const emptyShell =
          typeof wrapped === 'object' &&
          wrapped !== null &&
          !Array.isArray(wrapped) &&
          Object.keys(wrapped).length === 0;
        holder[key] = emptyShell && existing && typeof existing === 'object' ? existing : wrapped;
      } else if (!(key in holder) || typeof holder[key] !== 'object' || holder[key] === null) {
        holder[key] = isArray ? [] : {};
      }
      cursor = holder[key] as Record<string, unknown> | unknown[];
    }
  }
  return root;
}

/** 请求体示例（JSON 文本）：引用行按模型展开，普通行按类型给占位、点路径嵌套。
 * 没有任何可装配的行返回 null（调用方不动现有草稿）。 */
export function buildBodyExampleJson(
  rows: unknown,
  modelMap: Record<string, ApiModelRow> | null | undefined,
): string | null {
  const map = modelMapOf(modelMap);
  const named = rowsOf(rows).filter((row) => asText(row.name).trim());
  if (!named.length) return null;
  // 整体引用一个模型（导入的根引用形状）：请求体就是那个模型的对象。
  if (named.length === 1) {
    const only = named[0];
    const modelId = asText(only.modelId).trim();
    const model = modelOf(map, modelId);
    if (model) {
      const seen = new Set<string>([modelId]);
      return JSON.stringify(objectFromRows(refChildRows(model), map, seen), null, 2);
    }
  }
  return JSON.stringify(objectFromRows(named, map, new Set<string>()), null, 2);
}
