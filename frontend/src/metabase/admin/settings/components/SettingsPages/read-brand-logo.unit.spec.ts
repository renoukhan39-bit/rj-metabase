import { readBrandLogo } from "./read-brand-logo";

describe("readBrandLogo", () => {
  it("preserves the uploaded bytes", async () => {
    const file = new File([Uint8Array.of(137, 80)], "brand.png", {
      type: "image/png",
    });
    await expect(readBrandLogo(file)).resolves.toBe(
      "data:image/png;base64,iVA=",
    );
  });

  it.each([
    new File([], "empty.png", { type: "image/png" }),
    new File([new Uint8Array(256 * 1024 + 1)], "large.png", {
      type: "image/png",
    }),
    new File(["<svg/>"], "vector.svg", { type: "image/svg+xml" }),
  ])("rejects an unsupported upload", async (file) => {
    await expect(readBrandLogo(file)).rejects.toThrow("Choose a PNG");
  });
});
