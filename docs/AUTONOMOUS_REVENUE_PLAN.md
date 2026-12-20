# Proving the first autonomous sale

The goal remains open until an independent reviewer can trace a genuine customer payment to a product Money Machine built and published automatically. Report positive merchandise revenue after reversals, in the original currency, as of a UTC cutoff. Report profit separately.

At `5e8371d`, the console proved a synthetic draft and 13 artifacts. The example four orders and USD 35.96 are fixture inputs. No genuine payment has been verified.

## Delivery sequence

1. **Define attribution.** The workflow owner binds the successful build, QA, shop, package hash and immutable version to the publication job, machine actor, effect attempt and provider readback. Preserve the interval when that version was active. A purchase must fall in exactly one verified interval.
2. **Reconcile payments in parallel.** The data owner joins receipts, transactions, payments and adjustments by shop and provider identifiers. Count each paid line once across imports. Separate merchandise, discounts, tax, shipping and fees. Hold incomplete pages, ambiguous allocations, currency mismatches and unresolved disputes.
3. **Complete product preparation.** The workflow owner verifies genuine inputs, commissioned execution, product QA, distinct delivery links and provider draft readback. Keep the historical Notion action held until authoritative reconciliation. Never repeat an uncertain write.
4. **Verify publication safely.** Reuse the durable engine, preflight, standing authority and effect ledger. Exercise duplicate events, restart, timeout and provider readback in simulation. Preparation, manual activation and a missing response cannot establish machine publication.
5. **Rehearse independently.** Run a fresh staging workflow. Compare browser, API, persisted records and trace for the same run. Import the same simulated line twice, reverse it partly and then fully, and replay out of order. Require the same result after restart. A synthetic run always remains synthetic.
6. **Cross the live boundary only with explicit authority.** Identify the shop and allowed operations, verify authorized read access, and agree on any fee limit before enabling publication. Prefer an existing qualifying publication when its complete history is available. Otherwise use the verified workflow under that authority. Wait for an independent customer purchase. Never buy the product to meet the goal.
7. **Verify the result.** An independent reviewer rereads the provider records and automation history. Record sanitized evidence digests, the commit, workflow, publication, currency, merchandise amount, adjustments and cutoff. Reject manual, test, self-funded, unpaid, cancelled or fully reversed orders. If later evidence changes the result, recompute it and preserve the earlier cutoff.

## First regression case

A USD 12 digital item with a USD 2 discount and USD 0.80 tax contributes USD 10 in merchandise revenue. Importing twice still yields USD 10. A USD 2.50 merchandise refund leaves USD 7.50. Reversing the remainder leaves zero. Conflicting records or an unassigned refund leave the result unresolved.

The [Etsy API schema](https://www.etsy.com/openapi/generated/oas/3.0.0.json) defines transaction and adjustment fields. The [payment guide](https://developers.etsy.com/documentation/tutorials/payments/) covers read access. Keep raw provider and customer data outside Git and traces.
