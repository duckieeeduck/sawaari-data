# sawaari-data

Signed metro data for the Sawaari iPhone app. The app downloads `datapack.json` from this repo when the rider taps
Settings > Metro data > Update, checks its Ed25519 signature against the public key built into the app, and refuses
anything else. This repo holds data only, never code that runs on the phone.

- `sources/`: the data files (network, exits, ticket-site names, train hours). Edit these to change what riders see.
- `datapack.json`: the signed pack. Written only by the Publish workflow; never edit it by hand.
- `.github/workflows/publish.yml`: on every push that changes `sources/`, builds the next pack (version = last + 1),
  signs it with the `DATAPACK_KEY` secret and commits `datapack.json`.

One-time setup (owner only):
1. Settings > Secrets and variables > Actions > New repository secret: name `DATAPACK_KEY`, value = the whole
   private key file (lines from `-----BEGIN PRIVATE KEY-----` to `-----END PRIVATE KEY-----`).
2. Settings > Actions > General > Workflow permissions: "Read and write permissions".
3. No collaborators; two-factor authentication on the account.
