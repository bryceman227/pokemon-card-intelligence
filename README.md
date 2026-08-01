# Pokémon Card Intelligence — Launch Candidate RC1

A Dockerized Pokémon card research application with exact-printing search, condition/grade market analysis, persistent sales history, local accounts, per-user watchlists and portfolios, and a listing deal evaluator.

## Included

- Official Pokémon TCG catalog refresh and exact-printing autocomplete
- Card metadata, related printings, public-source collection, deduplication, and local history
- Separate raw and graded market analysis with interactive charts
- Account registration and sign-in with PBKDF2 password hashing and signed expiring sessions
- Per-user recently viewed cards, watchlists, holdings, and deal checks
- Admin-token protection for catalog refreshes
- Basic API rate limiting and security headers
- Docker health check, persistent data volume, backup script, smoke tests, GitHub Actions CI
- Privacy and terms templates

## Start locally

1. Copy `.env.example` to `.env`.
2. Change `TOKEN_SECRET` and `ADMIN_TOKEN` in `.env`.
3. Run:

```powershell
docker compose up --build
```

4. Open `http://localhost:8000`.
5. Create an account using **Sign in**.
6. Click **Refresh catalog** and enter the `ADMIN_TOKEN` from `.env`.

API documentation is available at `http://localhost:8000/docs`.

## Create the Git repository

From the project folder:

```powershell
.\scripts\init-git.ps1
```

Then create an empty GitHub repository, add it as the remote, and push the `main` branch.

## Back up local data

With the container running:

```powershell
.\scripts\backup.ps1
```

## Production boundary

This release is suitable for local use, demos, and a controlled single-instance beta. Before a broad public launch:

- Replace SQLite with managed PostgreSQL and formal migrations.
- Store secrets in the hosting provider, never in Git.
- Add verified email/password recovery or a managed identity provider.
- Use a licensed or contract-compliant sales-data feed.
- Add off-site backups, error monitoring, uptime monitoring, and audit logs.
- Obtain legal review of the privacy policy, terms, branding, and data-source usage.

The deal evaluator does not scrape active marketplace listings. It evaluates a listing entered by the user against locally preserved market data.


## Sprint 1: ranked catalog search and card permalinks

This release adds a ranked `/api/search` endpoint, searchable mixed-token queries, rarity and series filters, reusable search facets, faster autocomplete powered by the same search engine, and browser-addressable card pages at `/card/<card-id>`.

Examples: `Charizard 151`, `sv3 223`, `Rare Holo`, or `Base Set 4`.


## Market Intelligence (Sprint 2)

Card analysis now includes a transparent 0–100 research score derived from four visible components: liquidity, price stability, momentum, and data coverage. The score is deterministic and uses only the selected market, timeframe, and locally stored public sales. It is a research aid—not a prediction or financial advice.

## Deal Finder (Sprint 3)

The Deal Finder now evaluates user-entered listings with a conservative, fee-aware model. It calculates landed cost, lower-quartile comparable value, estimated resale proceeds after marketplace fees, outbound shipping, projected profit and ROI, discount to median, break-even resale price, and the maximum listing price that meets a chosen ROI target.

Every result includes a confidence rating and visible safeguards based on one-year comparable-sale count, price volatility, and market-intelligence risk. Deal checks can be filtered by verdict or minimum ROI and deleted from the user's history. The feature does not scrape marketplaces and is a research aid rather than financial advice.


## Intelligence Engine (Sprint 4)

The selected raw or graded market now receives a deterministic investment-research score, confidence score, recency-aware fair-value estimate, valuation range, visible component scores, and explicit data safeguards. Fair value uses a recency-weighted median plus a capped trend adjustment that shrinks when confidence is low. It is withheld when fewer than three usable matching sales exist. Raw and graded markets remain fully separate because the engine runs only against the market selected in the research toolbar.


## Deal Scanner (Sprint 5)

The Deal Scanner accepts up to 100 user-supplied listing candidates in a pipe-delimited format and evaluates them in one request. It ranks qualified listings with a transparent opportunity score based on projected ROI, discount to median, confidence, comparable-sale coverage, and the selected market's Intelligence Engine score.

Users can enforce a maximum landed cost, minimum ROI, minimum comparable-sales count, and minimum confidence. Rejected listings include explicit reasons. Qualifying candidates can optionally be saved to the existing deal-history table.

The scanner does not crawl or bypass marketplace restrictions. Listing data must be entered or exported by the user or supplied through a permitted integration.
