# sawaari-data

Signed metro data for the Sawaari iPhone app. The app downloads a signed pack from this repo when the rider taps
Settings > Metro data > Update, checks its Ed25519 signature against the public key built into the app, and refuses
anything else. This repo holds data only, never code that runs on the phone.

Two packs, always the same `dataVersion` and key, written by one publish run:

| File | Holds | Read by |
|---|---|---|
| `datapack.json` | Delhi only (`network.json`, `station-exits.json`, `tripozo-names.json`, optional `notices.json`) | Sawaari 1.2.x and older. Never carries a city file: those apps refuse a pack with a file name they do not know |
| `datapack-2.json` | The same Delhi files byte for byte, plus `city-<city>.json` for each city and the per-city on/off map | Sawaari 1.5 |

- `sources/`: the data files (network, exits, ticket-site names, train hours). Edit these to change what riders see.
- `sources/cities/<city>.json`: one file per non-Delhi city (`mumbai`, `bengaluru`, `hyderabad`, `chennai`, `kolkata`), the
  `city-<city>.json` of the city pack. Its `city` field must equal the file name, or the build stops.
- `datapack.json`, `datapack-2.json`: the signed packs. Written only by the Publish workflow; never edit them by hand.
- `.github/workflows/publish.yml`: on every push to `main` that changes `sources/` (or a manual run on `main`), builds the next version (last + 1) of both packs,
  signs them with the `DATAPACK_KEY` secret and commits them. A pack carries forward every city file and city switch of the
  previous pack unless the run replaces or drops it, so a Delhi-only change never rolls a city back.
- `scripts/build_data_pack.py`: the builder (a copy of the one in the Sawaari repo, `scripts/build_data_pack.py`). Reference:
  `docs/data-pack.md` in the Sawaari repo, section 7.

One-time setup (owner only):
1. Settings > Secrets and variables > Actions > New repository secret: name `DATAPACK_KEY`, value = the whole
   private key file (lines from `-----BEGIN PRIVATE KEY-----` to `-----END PRIVATE KEY-----`).
2. Settings > Actions > General > Workflow permissions: "Read and write permissions".
3. No collaborators; two-factor authentication on the account.

Switching one city (Actions > Publish data pack > Run workflow; each box takes city names separated by commas):
- Add or update: put the file at `sources/cities/<city>.json` (a higher `dataVersion` inside it for an update), enter the city in
  `enable_city` when it should go live, push.
- Switch off: `disable_city`. Takes effect at the next app launch after the pack installs. Switch back on: `enable_city`.
- Stop publishing a city file: delete `sources/cities/<city>.json` and run with the city in both `drop_city` and `disable_city`.
  A drop without a disable is refused: apps would silently fall back to an older bundled copy.

## City gate before signing (OWNER: not enabled yet)

Every city file must pass the Sawaari gate before a pack is signed: `swift test --filter "GateTests|CityIntegrityTests"`
(that runs every `<City>GateTests` class and the integrity tests). This repo has no MetroCore checkout, so the step is written
but commented out in `.github/workflows/publish.yml` ("City gate"). To switch it on:
1. Give this repo read access to the private Sawaari repository (a read-only token stored as an Actions secret; the workflow
   names it `METROCORE_READ`) and confirm the repository name and the branch or tag in the step.
2. Make the runner able to run Swift (a Linux Swift 6.1 toolchain; `ubuntu-latest` has none by default) [Unverified: the
   toolchain setup step is not written and has not been tried].
3. The step copies each `sources/cities/<city>.json` over the checkout's `MetroCore/Sources/MetroCore/Resources/cities/<city>/network.json`
   and runs the tests there [Unverified: this assumes the gate tests read the bundled city files; check the `<City>GateTests`
   classes when they exist].
4. Until then, run the same command in the Sawaari repo with the files copied in the same way, before pushing a city file here.
