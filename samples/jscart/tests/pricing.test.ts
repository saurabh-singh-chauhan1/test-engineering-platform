import { bulkDiscountPercent, lineTotal } from "../src/pricing";

test("no discount for a single item", () => {
  expect(bulkDiscountPercent(1)).toBe(0);
});

test("line total for a standard customer", () => {
  expect(lineTotal(250, 2)).toBe(500);
});
