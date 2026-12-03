# ─────────────────────────────────────────────────────────────────────────────
# File:     scripts/create_iebc_stripe_products_2026-12-03_0425.py
# Created:  2026-12-03 04:25 UTC
# Purpose:  Create the IEBC Stock Education Membership product and its two
#           prices in Stripe ($4.99/month, $49.99/year). Safe to re-run: it
#           finds existing prices by lookup_key instead of creating duplicates.
# ─────────────────────────────────────────────────────────────────────────────
"""
Usage:
    STRIPE_SECRET_KEY=sk_test_... python scripts/create_iebc_stripe_products_2026-12-03_0425.py

Run it first with a test key (sk_test_...), then again with the live key
(sk_live_...). Copy the printed price IDs into your environment (Render):
    STRIPE_PRICE_IEBC_MONTHLY=price_...
    STRIPE_PRICE_IEBC_ANNUAL=price_...
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import stripe

import config

M = config.IEBC_MEMBERSHIP


def main() -> int:
    key = os.getenv("STRIPE_SECRET_KEY") or config.STRIPE_SECRET_KEY
    if not key:
        print("STRIPE_SECRET_KEY is not set.")
        return 1
    stripe.api_key = key
    mode = "LIVE" if key.startswith(("sk_live", "rk_live")) else "TEST"
    print(f"Stripe mode: {mode}")

    lookup_keys = [p["lookup_key"] for p in M["plans"].values()]
    existing = {p.lookup_key: p for p in
                stripe.Price.list(lookup_keys=lookup_keys, active=True, expand=["data.product"]).data}

    product = None
    for p in existing.values():
        product = p.product
        break
    if product is None:
        found = stripe.Product.search(query=f"metadata['iebc_product']:'{M['metadata_product']}' AND active:'true'")
        product = found.data[0] if found.data else None
    if product is None:
        product = stripe.Product.create(
            name=M["product_name"],
            description="Educational stock breakdowns and the four IEBC Model Portfolios. "
                        + M["disclaimer"],
            metadata={"iebc_product": M["metadata_product"]},
        )
        print(f"Created product {product.id}")
    else:
        print(f"Using existing product {product.id}")

    env_names = {"monthly": "STRIPE_PRICE_IEBC_MONTHLY", "annual": "STRIPE_PRICE_IEBC_ANNUAL"}
    results = {}
    for name, plan in M["plans"].items():
        cents = round(plan["price"] * 100)
        price = existing.get(plan["lookup_key"])
        if price and price.unit_amount == cents and price.recurring.interval == plan["interval"]:
            print(f"{name}: existing price {price.id}")
        else:
            # transfer_lookup_key moves the key off an old price if the amount changed
            price = stripe.Price.create(
                product=product.id,
                currency="usd",
                unit_amount=cents,
                recurring={"interval": plan["interval"]},
                lookup_key=plan["lookup_key"],
                transfer_lookup_key=True,
                nickname=f"IEBC Membership — {plan['label']}",
                metadata={"product": M["metadata_product"], "plan": name},
            )
            print(f"{name}: created price {price.id} (${plan['price']}/{plan['interval']})")
        results[env_names[name]] = price.id

    print("\nAdd these to your environment (Render → Environment):")
    for k, v in results.items():
        print(f"{k}={v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
