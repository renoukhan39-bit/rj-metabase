import userEvent from "@testing-library/user-event";
import fetchMock from "fetch-mock";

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

interface SetupOpts {
  mockDashboard?: Dashboard;
}

const setup = async ({
  mockDashboard = createMockDashboard(),
}: SetupOpts = {}) => {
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
    await setup({
      mockDashboard: createMockDashboard({
        related: {
          "dashboard-packs": [
            { title: "Retail sales for Orders", description: "", url },
          ],
        },
      }),
    });
    const sidebar = within(screen.getByRole("complementary"));
    expect(
      sidebar.getByRole("heading", { name: "Dashboard packs" }),
    ).toBeVisible();
    expect(
      sidebar.getByRole("link", { name: "Retail sales for Orders" }),
    ).toHaveAttribute("href", url);
  });

  it.each([204, 403, 500])(
    "shows a failed save for HTTP %i and lets the user retry",
    async (status) => {
      const mockDashboard = createMockDashboard({
        name: "Retail sales for Orders",
      });
      await setup({ mockDashboard });
      fetchMock.modifyRoute("auto-dashboard-save", {
        response:
          status === 204
            ? { status }
            : { status, body: { message: "Could not save dashboard" } },
      });

      const header = within(screen.getByTestId("automatic-dashboard-header"));
      await userEvent.click(header.getByRole("button", { name: "Save this" }));
      const result = await header.findByText(/^(Saved|Save failed)$/);
      expect(result).toHaveTextContent("Save failed");
      expect(
        header.queryByRole("link", { name: "See it" }),
      ).not.toBeInTheDocument();

      fetchMock.modifyRoute("auto-dashboard-save", { response: mockDashboard });
      await userEvent.click(result);
      expect(
        await header.findByRole("button", { name: "Saved" }),
      ).toBeDisabled();
      expect(header.getByRole("link", { name: "See it" })).toHaveAttribute(
        "href",
        `/dashboard/${mockDashboard.id}-retail-sales-for-orders`,
      );
    },
  );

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
