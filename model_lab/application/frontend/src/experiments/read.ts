export function record(input: unknown): Record<string, unknown> {
  if (!input || typeof input !== "object" || Array.isArray(input)) throw new Error("报告缺少预期的数据对象。");
  return input as Record<string, unknown>;
}

export function list(input: unknown) {
  if (!Array.isArray(input) || input.length === 0) throw new Error("报告缺少有效的记录。");
  return input.map(record);
}

export function numberValue(input: unknown, max = Number.MAX_SAFE_INTEGER) {
  if (typeof input !== "number" || !Number.isFinite(input) || input < 0 || input > max) {
    throw new Error("报告包含缺失或超出范围的数值。");
  }
  return input;
}

export function count(input: unknown) {
  const n = numberValue(input);
  if (!Number.isSafeInteger(n)) throw new Error("计数和步数必须为整数。");
  return n;
}

export function booleanValue(input: unknown) {
  if (typeof input !== "boolean") throw new Error("报告缺少预期的布尔字段。");
  return input;
}

export function percent(value: number) {
  return (value * 100).toFixed(2) + "%";
}

export function pretty(value: number) {
  return value.toLocaleString("en-US");
}
