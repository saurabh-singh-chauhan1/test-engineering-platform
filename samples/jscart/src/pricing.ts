/** Prices are in cents to avoid floating point rounding. */

export type Tier = "standard" | "gold" | "platinum";

const TIER_DISCOUNT: Record<Tier, number> = { standard: 0, gold: 5, platinum: 10 };

/**
 * Percentage discount for a quantity of the same item.
 *
 * 10 or more items get 5%, 50 or more get 10%, 100 or more get 15%.
 * Throws a RangeError for a negative quantity.
 */
export function bulkDiscountPercent(quantity: number): number {
  if (quantity < 0) {
    throw new RangeError("quantity must not be negative");
  }
  if (quantity >= 100) return 15;
  if (quantity >= 50) return 10;
  if (quantity > 10) return 5;
  return 0;
}

/**
 * Total price in cents for `quantity` items at `unitCents` each, after the bulk discount and the customer's
 * tier discount (standard 0%, gold 5%, platinum 10%). The two discounts add up, capped at 20%.
 * The result is rounded to the nearest cent.
 */
export function lineTotal(unitCents: number, quantity: number, tier: Tier = "standard"): number {
  const percent = Math.min(bulkDiscountPercent(quantity) + TIER_DISCOUNT[tier], 20);
  return Math.round((unitCents * quantity * (100 - percent)) / 100);
}

/**
 * Shipping cost in cents for a parcel weight in kg.
 * Free for orders of 5000 cents or more. Otherwise 499 up to 2 kg, 899 up to 10 kg, and 1499 above 10 kg.
 * Throws a RangeError when the weight is not positive.
 */
export function shippingCents(weightKg: number, orderCents: number): number {
  if (weightKg <= 0) {
    throw new RangeError("weight must be positive");
  }
  if (orderCents >= 5000) return 0;
  if (weightKg <= 2) return 499;
  if (weightKg <= 10) return 899;
  return 1499;
}
