# Roadmap

## Planned After `v0.1.0`

- **Additional identity providers.** Today the gateway supports only GitHub OAuth 2.1. We plan to add pluggable identity providers, starting with Google.
- **Dynamic Client Registration (DCR) rate-limiter hardening.** Today `_extract_client_ip` reads the leftmost `X-Forwarded-For` entry (see [docs/security.md](docs/security.md#known-trade-offs)). Options include configuring trusted proxies explicitly, reading the rightmost hop when a proxy appends to the header, or adding a global `POST /register` ceiling so spoofed headers cannot churn the `20`-client LRU store.

If one of these blocks your setup, open an issue with your proxy and identity provider details.
