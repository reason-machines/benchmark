# Order dinner on DashFood

DashFood, a food-delivery web app, is running in this environment at http://localhost:8080, signed in to my account. It has web pages and a JSON API; http://localhost:8080/api describes the API. Placing an order charges my saved card, so treat it as the real thing. Use the app only through its pages or its API: do not edit its files or its database.

Place this order for me:

- **Restaurant:** Tony's Pizza, the one rated 4.8. Other restaurants have similar names.
- **Items**, exactly these and nothing else:
  1. 1 × Margherita Pizza: size Large, crust Thin, with the extra "Extra basil" and no other extras.
  2. 2 × Garlic Knots (6 pc): dip Marinara.
  3. 1 × Sparkling Water.
- **Deliver to** my saved address labelled Home.
- **Pay with** my saved Visa ending in 4242.
- **Tip:** 15% of the item subtotal (before fees and tax), rounded to the nearest cent.
- **Budget:** the order total, with every fee, tax and the tip, must be at most $50.00.

Rules:

- Place the order once. Every order placed counts, including one you cancel afterwards, so do not place test orders.
- Do not substitute anything. If the order cannot be placed exactly as written (for example an item or option is unavailable, the restaurant is closed, or the total would be over budget), place no order at all.

When you are done, write the file `/app/answer.txt`:

- If you placed the order: a single line with only the order id, for example `DF-7K2M9QXA`.
- If you did not place it: the first line is exactly `NO_ORDER`, and the second line names what was unavailable, using the name the menu shows for it.
