import { isID, isNumericBaseType, isa } from "metabase-lib/v1/types/utils/isa";
import type { DatasetColumn } from "metabase-types/api";

const PERIOD_UNITS = new Set(["day", "week", "month", "quarter", "year"]);

export function supportsPeriodChange(columns: DatasetColumn[]): boolean {
  return (
    columns.length === 2 &&
    columns.some((column) => isNumericBaseType(column) && !isID(column)) &&
    columns.some(({ effective_type, base_type, unit }) => {
      const type = effective_type ?? base_type;
      return (
        isa(type, "type/HasDate") &&
        (unit && unit !== "default"
          ? PERIOD_UNITS.has(unit)
          : isa(type, "type/Date"))
      );
    })
  );
}

export function isChangeTrigger(value?: string | null) {
  return value === "change_up" || value === "change_down";
}

export function parseChangePercent(input: string): number | null {
  const value = input.trim();
  if (!/^(?:\d+(?:\.\d{0,2})?|\.\d{1,2})$/.test(value)) {
    return null;
  }

  const [whole, fraction = ""] = value.split(".");
  const basisPoints = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  return basisPoints > 0 && basisPoints <= 2147483647 ? basisPoints : null;
}
