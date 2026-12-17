import { createMockColumn } from "metabase-types/api/mocks";

import { parseChangePercent, supportsPeriodChange } from "./period-change";

describe("percentage thresholds", () => {
  it.each([
    ["0.01", 1],
    [".25", 25],
    ["10", 1000],
    ["1.15", 115],
    ["21474836.47", 2147483647],
  ] as const)("converts %s to integer basis points", (input, expected) => {
    expect(parseChangePercent(input)).toBe(expected);
  });

  it.each(["", "0", "-1", "1.234", "1e2", "21474836.48", "12abc"])(
    "rejects %j",
    (input) => expect(parseChangePercent(input)).toBeNull(),
  );
});

describe("eligible time series", () => {
  const money = createMockColumn({ base_type: "type/Decimal" });
  const date = createMockColumn({ base_type: "type/Date" });
  const timestamp = createMockColumn({ base_type: "type/DateTime" });

  it("accepts a date or a date breakout in either column order", () => {
    expect(supportsPeriodChange([date, money])).toBe(true);
    expect(supportsPeriodChange([money, { ...timestamp, unit: "week" }])).toBe(
      true,
    );
  });

  it("requires a single measure and a supported period", () => {
    expect(supportsPeriodChange([timestamp, money])).toBe(false);
    expect(supportsPeriodChange([date, money, money])).toBe(false);
    expect(
      supportsPeriodChange([date, { ...money, semantic_type: "type/FK" }]),
    ).toBe(false);
    expect(supportsPeriodChange([{ ...timestamp, unit: "hour" }, money])).toBe(
      false,
    );
  });
});
