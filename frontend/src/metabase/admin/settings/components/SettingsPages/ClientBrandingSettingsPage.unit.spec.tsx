import userEvent from "@testing-library/user-event";

import {
  findRequests,
  setupPropertiesEndpoints,
  setupSettingsEndpoints,
  setupUpdateSettingEndpoint,
} from "__support__/server-mocks";
import { createMockSettingsState } from "__support__/state";
import { fireEvent, renderWithProviders, screen } from "__support__/ui";
import { createMockSettings } from "metabase-types/api/mocks";

import { ClientBrandingSettingsPage } from "./ClientBrandingSettingsPage";

function setup(logo: string | null = null) {
  const settings = createMockSettings({
    "site-url": "https://analytics.example.com",
    "rj-brand-logo": logo,
    "rj-brand-colors": { brand: "#112233", accent0: "#334455" },
  });
  setupPropertiesEndpoints(settings);
  setupSettingsEndpoints([]);
  setupUpdateSettingEndpoint();
  renderWithProviders(<ClientBrandingSettingsPage />, {
    storeInitialState: { settings: createMockSettingsState(settings) },
  });
}

describe("ClientBrandingSettingsPage", () => {
  it("shows the canonical domain and saves both colors together", async () => {
    setup();
    expect(
      await screen.findByDisplayValue("analytics.example.com"),
    ).toBeVisible();
    fireEvent.change(await screen.findByLabelText("Primary color"), {
      target: { value: "#abcdef" },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save colors" }));
    const [request] = await findRequests("PUT");
    expect(request.url).toMatch(/\/api\/setting\/rj-brand-colors$/);
    expect(request.body).toEqual({
      value: { brand: "#abcdef", accent0: "#334455" },
    });
  });

  it("restores the default logo by clearing the uploaded value", async () => {
    setup("api/session/illustration/rj-brand-logo?v=123");
    await userEvent.click(
      await screen.findByRole("button", { name: "Restore default logo" }),
    );
    const [request] = await findRequests("PUT");
    expect(request.url).toMatch(/\/api\/setting\/rj-brand-logo$/);
    expect(request.body).toEqual({ value: null });
  });
});
