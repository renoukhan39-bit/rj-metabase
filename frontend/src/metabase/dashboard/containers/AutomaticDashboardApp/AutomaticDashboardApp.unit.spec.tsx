import userEvent from "@testing-library/user-event";

import {
  setupAutoDashboardEndpoints,
  setupDatabaseListEndpoint,
} from "__support__/server-mocks";
import { createMockDashboardState } from "__support__/state";
import { createMockEntitiesState } from "__support__/store";
import {
  renderWithProviders,
  screen,
  waitForDashboardToLoad,
  within,
} from "__support__/ui";
import { Route } from "metabase/router";
import type { Dashboard } from "metabase-types/api";
import {
  createMockDashboard,
  createMockDashboardQueryMetadata,
  createMockDatabase,
} from "metabase-types/api/mocks";

import { AutomaticDashboardApp } from "./AutomaticDashboardApp";

const TEST_DATABASE_WITH_ACTIONS = createMockDatabase({
  settings: { "database-enable-actions": true },
});

const setup = async (mockDashboard: Dashboard = createMockDashboard()) => {
  const dashboardId = mockDashboard.id;

  setupAutoDashboardEndpoints(
    mockDashboard,
    createMockDashboardQueryMetadata({
      databases: [TEST_DATABASE_WITH_ACTIONS],
    }),
  );
  setupDatabaseListEndpoint([TEST_DATABASE_WITH_ACTIONS]);

  renderWithProviders(
    <Route path="/auto/dashboard/*" element={<AutomaticDashboardApp />} />,
    {
      withRouter: true,
      initialRoute: `/auto/dashboard/table/${dashboardId}`,
      storeInitialState: {
        dashboard: createMockDashboardState({ dashboardId }),
        entities: createMockEntitiesState({
          databases: [TEST_DATABASE_WITH_ACTIONS],
        }),
      },
    },
  );

  await waitForDashboardToLoad();

  return {
    dashboardId,
  };
};

describe("AutomaticDashboardApp", () => {
  it("links to each compatible dashboard pack from the table X-ray", async () => {
    const url = "/auto/dashboard/table/1/rule/TransactionTable/RetailSales";
    await setup(
      createMockDashboard({
        related: {
          "dashboard-packs": [
            { title: "Retail sales for Orders", description: "", url },
          ],
        },
      }),
    );
    const sidebar = within(screen.getByRole("complementary"));
    expect(
      sidebar.getByRole("heading", { name: "Dashboard packs" }),
    ).toBeVisible();
    expect(
      sidebar.getByRole("link", { name: "Retail sales for Orders" }),
    ).toHaveAttribute("href", url);
  });

  it("Shows 'See it' link next to Save button when dashboard is saved", async () => {
    const { dashboardId } = await setup();
    await userEvent.click(screen.getByRole("button", { name: "Save this" }));
    const savedButton = await screen.findByRole("button", { name: "Saved" });
    expect(savedButton).toBeDisabled();
    const seeItLink = within(
      screen.getByTestId("automatic-dashboard-header"),
    ).getByRole("link", { name: "See it" });
    expect(seeItLink).toHaveAttribute(
      "href",
      `/dashboard/${dashboardId}-dashboard`,
    );
  });
});
