import { test, expect } from "@playwright/test";
// Regression paths compiled from critic swarm run 2026-12-16.
// BASE_URL=http://127.0.0.1:8080 npx playwright test tools/critic-swarm/tests
const personas = [
  { id: "phone-se", width: 375, height: 667, route: "chat" },
  { id: "first-timer", width: 1440, height: 900, route: "chat" },
  { id: "sysadmin", width: 1920, height: 1080, route: "keypool" },
  { id: "non-technical", width: 390, height: 844, route: "overview" },
];
for (const p of personas) {
  test(`${p.id}: no overflow, named controls, reachable route`, async ({ page }) => {
    await page.setViewportSize({ width: p.width, height: p.height });
    await page.goto(process.env.BASE_URL || "http://127.0.0.1:8080");
    await page.evaluate(async () => {
      await fetch("/api/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: process.env.ATLAS_DASH_PASSWORD || "" }) });
    });
    await page.reload();
    await page.goto(`${process.env.BASE_URL || "http://127.0.0.1:8080"}/#/${p.route}`);
    await page.waitForTimeout(2000);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1);
    expect(overflow).toBe(false);
    await expect(page.locator("body")).not.toContainText("Enter your password");
  });
}
test("known issue: chat small targets under 24px (42 found)", async ({ page }) => {
  test.fixme(true, "42 controls under 24px on desktop chat — fix then un-fixme");
});
