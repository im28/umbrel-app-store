# im28's Umbrel Community App Store

Personal [umbrelOS](https://umbrel.com) app store.

| App | What it does |
|---|---|
| `im28-public-gateway` | Everything public, in one place: its own Tailscale node and Funnel per service, limited to the paths it needs. `photos` serves Immich share links ([Immich Public Proxy](https://github.com/alangrainger/immich-public-proxy)); `books` serves BookOrbit's OPDS catalog and Readest/KOReader sync; `fitness` serves all of SparkyFitness for the family. Replaces `im28-photos-share`. |
| `im28-storyteller` | [Storyteller](https://storyteller-platform.dev): turns ebooks plus audiobooks into read-along books. Files → Books is the watched folder. |
| `im28-bookorbit` | [BookOrbit](https://bookorbit.app) ebook library (OPDS, Readest/KOReader sync) with [Shelfmark](https://github.com/calibrain/shelfmark) inside, and a shim from `images/bookorbit-shim` so Book Requests search and download by themselves, and a [Transmission](https://transmissionbt.com) for torrent sources. Standard Ebooks, Project Gutenberg and LibriVox are built in. |
| `im28-sparkyfitness` | [SparkyFitness](https://github.com/CodeWithCJ/SparkyFitness) food, exercise and body tracking for the family, from the project's own Umbrel package. Reached through `im28-public-gateway`'s `fitness` node. Sign-ups are open only while the folder `data/open-signups` exists. AI features can use the owner's ChatGPT plan through `images/chatgpt-bridge`. |
| `im28-t3-code` | [T3 Code](https://t3.codes) server: runs Claude Code agents on the Umbrel, driven from the T3 desktop, web and mobile apps, plus a Linux desktop with Chromium (Cua) for agents to browse in. Its image is built from `images/t3-code` by GitHub Actions. |

Add this repo's URL in umbrelOS → App Store → ⋯ → Community App Stores.

This repo holds no secrets. The Tailscale auth key is placed on the device after install
(`${APP_DATA_DIR}/data/tailscale*/authkey`), used once, then deleted.
