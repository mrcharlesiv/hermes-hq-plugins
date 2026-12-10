# hermes-hq-gbrain (Beta)

Connect your local [GBrain](https://github.com/garrytan/gbrain) knowledge graph to Hermes and Hermes HQ.

## What it adds

- **A GBrain page in Hermes HQ** (`More › Plugin Pages › GBrain`) and Hermes Desktop:
  - **Search:** hybrid (semantic + keyword) and exact keyword search across pages and facts.
  - **Pages:** browse pages, inspect Compiled Truth, Timeline, Backlinks, and linked graph neighbors.
  - **Facts:** recall saved memory facts and add new facts directly.
  - **Health & Setup:** inspect GBrain CLI version, engine status, stats, run `gbrain doctor`, trigger `gbrain sync`, and control bot permissions.
- **Read-only bot tools (on by default):** `gbrain_query`, `gbrain_get_page`, `gbrain_recall`.
- **Opt-in bot write tools (off by default):** `gbrain_remember`, `gbrain_put_page` (turn on *Allow bots to write* in Health & Setup).
- **Opt-in 1:1 auto-recall (off by default):** quietly pulls relevant GBrain facts into private 1:1 chats.
- **Slash command:** `/gbrain status`, `/gbrain query <topic>`, `/gbrain doctor`, `/gbrain sync`.

## Safety & privacy

- Every CLI call runs with `shell=False`, explicit argv lists, timeouts, and output caps.
- Read routes only allow read-only GBrain subcommands.
- Works seamlessly alongside **Proactivity (Beta)**: turn on **GBrain** under `Settings › Proactivity (Beta) › What It May Read` to let check-ins pull read-only background context from your brain.
