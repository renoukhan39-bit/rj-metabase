import { createMockSettingsState, createMockState } from "__support__/state";
import {
  createMockTokenFeatures,
  createMockTokenStatus,
} from "metabase-types/api/mocks";

import {
  getDocsUrl,
  getIsPaidPlan,
  getLearnUrl,
  getStoreUrl,
  getUpgradeUrl,
} from "./settings";

describe("getUpgradeUrl", () => {
  it.each([
    {
      content: "license",
      users: 1,
      features: { hosting: false, sso_jwt: false },
      params:
        "?utm_source=product&utm_medium=upsell&utm_content=license&source_plan=oss&utm_users=1",
    },
    {
      content: "permissions_top",
      users: 2,
      features: { hosting: true, sso_jwt: false },
      params:
        "?utm_source=product&utm_medium=upsell&utm_content=permissions_top&source_plan=starter&utm_users=2",
    },
    {
      content: "license",
      users: 3,
      features: { hosting: false, sso_jwt: true },
      params:
        "?utm_source=product&utm_medium=upsell&utm_content=license&source_plan=pro-self-hosted&utm_users=3",
    },
    {
      content: "license",
      users: undefined,
      features: { hosting: true, sso_jwt: true },
      params:
        "?utm_source=product&utm_medium=upsell&utm_content=license&source_plan=pro-cloud",
    },
  ])("should set utm_source", ({ content, features, users, params }) => {
    const state = createMockState({
      settings: createMockSettingsState({
        "token-features": createMockTokenFeatures(features),
        "active-users-count": users,
      }),
    });

    const url = new URL(getUpgradeUrl(state, { utm_content: content }));
    expect(url.search).toEqual(params);
  });
});

describe("getIsPaidPlan", () => {
  it("should return false if there is no token", () => {
    const state = createMockState({
      settings: createMockSettingsState({
        "token-status": null,
      }),
    });

    expect(getIsPaidPlan(state)).toEqual(false);
  });

  it("should return false if there is an invalid token", () => {
    const state = createMockState({
      settings: createMockSettingsState({
        "token-status": createMockTokenStatus({ valid: false }),
      }),
    });

    expect(getIsPaidPlan(state)).toEqual(false);
  });

  it("should return true if there is a valid token", () => {
    const state = createMockState({
      settings: createMockSettingsState({
        "token-status": createMockTokenStatus({ valid: true }),
      }),
    });

    expect(getIsPaidPlan(state)).toEqual(true);
  });
});

// function withTempSetting(settingName, settingValue, thunk) {
//   const origVal = MetabaseSettings.get(settingName);
//   MetabaseSettings.set(settingName, settingValue);
//   try {
//     thunk();
//   } finally {
//     MetabaseSettings.set(settingName, origVal);
//   }
// }

describe("getLearnUrl", () => {
  it.each([
    ["", "getting-started/start"],
    ["unknown", "getting-started/start"],
    [
      "metabase-basics/getting-started/models#skip-the-sql-variables",
      "data-modeling/models/models",
    ],
    [
      "metabase-basics/querying-and-dashboards/sql-in-metabase/field-filters",
      "questions/native-editor/field-filters",
    ],
    [
      "grow-your-data-skills/learn-sql/debugging-sql/sql-syntax",
      "troubleshooting-guide/sql",
    ],
    [
      "metabase-basics/administration/administration-and-operation/making-dashboards-faster",
      "troubleshooting-guide/db-performance",
    ],
  ])("links %s to an available RJ guide", (topic, guide) => {
    expect(getLearnUrl(topic)).toBe(
      "https://github.com/renoukhan39-bit/rj-metabase/blob/main/docs/" +
        guide +
        ".md",
    );
  });
});

describe("getDocsUrl", () => {
  it.each([
    ["abcdef1", "abcdef1"],
    ["?", "main"],
    [undefined, "main"],
  ])("links to the shipped documentation for build %s", (hash, revision) => {
    const state = createMockState({
      settings: createMockSettingsState({ version: { hash } }),
    });
    expect(
      getDocsUrl(state, { page: "questions/start", anchor: "models" }),
    ).toBe(
      `https://github.com/renoukhan39-bit/rj-metabase/blob/${revision}/docs/questions/start.md#models`,
    );
  });

  it("handles docs site search with utm params", () => {
    const state = createMockState({
      settings: createMockSettingsState({
        "token-features": createMockTokenFeatures({ hosting: false }),
      }),
    });

    const url = new URL(
      getDocsUrl(state, {
        searchQuery: "kitten meow",
        utm: {
          utm_medium: "command-palette",
          utm_campaign: "docs-search",
        },
      }),
    );
    expect(url.pathname).toBe("/renoukhan39-bit/rj-metabase/search");
    expect(url.searchParams.get("q")).toBe("path:docs kitten meow");
    expect(url.searchParams.get("utm_source")).toBe("product");
    expect(url.searchParams.get("utm_medium")).toBe("command-palette");
    expect(url.searchParams.get("utm_campaign")).toBe("docs-search");
    expect(url.searchParams.get("source_plan")).toBe("oss");
  });
});

describe("getStoreUrlFromState", () => {
  it("should return the correct URL", () => {
    const state = createMockState({
      settings: createMockSettingsState({
        "store-url": "https://test-store.metabase.com",
      }),
    });

    expect(getStoreUrl(state)).toBe("https://test-store.metabase.com/");

    expect(getStoreUrl(state, "account/manage/plans")).toBe(
      "https://test-store.metabase.com/account/manage/plans",
    );
  });

  it("should return for falsey values", () => {
    const stateUndefined = createMockState({
      settings: createMockSettingsState({
        "store-url": undefined,
      }),
    });

    const stateCorruptedString = createMockState({
      settings: createMockSettingsState({
        "store-url": "false",
      }),
    });

    expect(getStoreUrl(stateUndefined)).toBe("https://store.metabase.com/");
    expect(getStoreUrl(stateCorruptedString)).toBe(
      "https://store.metabase.com/",
    );
  });
});
