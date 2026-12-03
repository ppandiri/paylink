# Embed Paylink

Give customers a checkout link in the software they already use. Keep bearer credentials in your backend. Issue keys using `flask --app app issue-key` with minimum scopes. Rotate by issuing a replacement, migrating clients, and running `flask --app app revoke-key KEY_ID`.

```sh
curl "${PAYLINK_URL}/api/v1/payment-links" \
  -H "Authorization: Bearer ${PAYLINK_API_KEY}" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: order-1042-create' \
  -d '{"amount_minor":1234,"currency":"USD","description":"Invoice 1042","external_reference":"order-1042","expires_in":86400}'
```

| Method and path | Scope | Behavior |
| --- | --- | --- |
| POST `/api/v1/payment-links` | `links:write` | Create and return the payment ID, status and Paylink URL. |
| GET `/api/v1/payment-links/{id}` | `links:read` | Read the current status and associated transaction IDs. |
| POST `/api/v1/payment-links/{id}/cancel` | `links:write` | Send an empty JSON object. Cancels a request before an active Finix page exists. |
| GET `/api/v1/transactions/{id}` | `transactions:read` | Read verified processor/accounting state and refunds. |
| POST `/api/v1/transactions/{id}/refund` | `refunds:write` | Send an amount in `amount_minor`. Enqueues a referenced card refund. |

POST requests require an idempotency key of 8–128 characters. After transport errors, repeat the operation with the same key and payload. A changed payload with the same key returns 409. Financial fields use cents in USD or CAD. A not-found response also protects IDs owned by another tenant. Error bodies use `{"error":{"code":"..."}}`. Keys are limited to 120 requests per minute. Use a unique `external_reference` per merchant and an optional `customer_reference`.

## Webhooks

Operators register callbacks with `flask --app app webhook-target MERCHANT_EMAIL URL`. Hosts must be approved via `OUTBOUND_WEBHOOK_HOSTS`. Store the output signing secret securely. Verify `Paylink-Signature` with constant-time comparison of `v1=` followed by the base64 HMAC-SHA256 over `timestamp + "." + raw_body`. Check freshness using `Paylink-Timestamp`, and deduplicate on `Paylink-Event-Id`. Events may arrive out of order. Read the payment or transaction endpoint for the current verified state.

## Adding an accounting adapter

Implement the provider’s authorization, credential refresh, revocation, normalized invoice retrieval, durable payment write and read-back. Register it in `integrations.ADAPTERS`, add connector routes, and enqueue provider-scoped invoice jobs. Keep the tenant and provider resource checks and express unsupported operations as capabilities. QuickBooks currently connects one realm per merchant. A change to a different company requires operator review to protect historical invoice associations.

Paylink creates the linked gross QuickBooks Payment. Refunds, ACH returns, disputes, processor fees and net deposits require accounting review. A hosted link already issued can remain usable until expiry if the underlying invoice changes. Confirmed residuals come from Finix Billing Settlements and Billing Transfers.
