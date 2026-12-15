# SAWAARI-1.5: city packs for the data repo

Branch `v15-city-packs`. Not merged, not pushed. Delete this file after the merge if you do not want it in `main`.

## What changes

One publish run now writes two signed packs with the same `dataVersion`, date and key:

| File | Holds | Read by |
|---|---|---|
| `datapack.json` | Delhi only: `network.json`, `station-exits.json`, `tripozo-names.json`. Never a city file, never a `cities` key | Sawaari 1.2.x and older (apps up to 1.2.1 refuse a pack with an unknown file name) |
| `datapack-2.json` | The same Delhi files byte for byte, plus `city-<city>.json` for each file in `sources/cities/`, plus `manifest.cities` only when a run switches a city on or off | Sawaari 1.5 (`DataPackConfig.cityPackURL`) |

Files changed:
- `scripts/build_data_pack.py`: replaced by the Sawaari repo's current builder. New options `--city`, `--enable-city`, `--disable-city`, `--drop-city`, `--legacy-out`. Without them it writes what the old copy wrote.
- `.github/workflows/publish.yml`: the template from `tools/sawaari-data`. Reads `sources/cities/<city>.json`, writes both packs, carries every city file and switch of the previous pack forward. New run-workflow boxes: `enable_city`, `disable_city`, `drop_city`. The city gate step stays commented out.
- `.github/workflows/publish.yml`, one addition: the job runs only on `refs/heads/main`.
- `sources/cities/`: empty (`.gitkeep`). City files are not in this branch.
- `README.md`: describes the above.

Unchanged: secret name `DATAPACK_KEY`, key id `k1`, the signing code, the URL of `datapack.json`, the concurrency group, the permissions.

Cities are off by default. A city file in `sources/cities/` ships in `datapack-2.json` but nothing switches it on. A city that only a pack carries needs an explicit `enabled`, which only the `enable_city` box writes.

## Triggers

- `push` to `main`, only when a file under `sources/**` changes. A push to any other branch does not run it.
- `workflow_dispatch` (manual, Actions tab). The job guard `github.ref == 'refs/heads/main'` now blocks a manual run picked on another branch.

## Before you merge

1. Put the final city files in `sources/cities/<city>.json` (city names: `mumbai`, `bengaluru`, `hyderabad`, `chennai`, `kolkata`). Source: the Sawaari repo, `MetroCore/Sources/MetroCore/Resources/cities/<city>/network.json`. The file's `city` field must equal the file name or the build stops.
2. Run the gate in the Sawaari repo with those files in place: `swift test --filter "GateTests|CityIntegrityTests"`. The workflow does not run it (README, "City gate before signing").
3. Check the repo settings are as before: secret `DATAPACK_KEY` exists, Workflow permissions are "Read and write".

## Merge

1. `git push -u origin v15-city-packs` (a push to this branch publishes nothing), open a pull request into `main`, merge it.
2. Timing: 1.5 reads only `datapack-2.json`, which does not exist on `main` until the first publish. [Inference] Until then a 1.5 install gets no data updates. Merging earlier than the 1.5 release is safe for older apps (their `datapack.json` has the same data). Do the merge and the first publish no later than the day 1.5 reaches users.
3. The merge push starts a publish only if it changes a file under `sources/`. Adding `sources/cities/*.json` or `.gitkeep` does. If it does not run, use Actions > Publish data pack > Run workflow on `main`.
4. Leave `enable_city` empty on the first run. Switch a city on later with its own run (`enable_city` = the city name), once its local-rider sign-off is done.
5. [Inference from the D report] Both packs share one `dataVersion`. A device that installed `datapack.json` vN under 1.2 and then updates to 1.5 sees `datapack-2.json` vN as already up to date, so city files reach it with the next publish. The `enable_city` run does that.

## What to check on the first run

In the Actions log (Build and sign step):
- Green. The public key printed at the end equals the `k1` key in the app (`DataPackKeys.production`). The log never contains the private key.
- One `wrote datapack-2.json ...` line, one `wrote datapack.json ... Delhi only` line, one `city-<city>.json` line per city file, no `cities:` line unless you enabled one.

In the repo afterwards (the Commit step commits both files as "Data pack <date>"):
- `datapack.json` and `datapack-2.json` both changed; nothing else.
- Same `dataVersion` in both, one higher than before.
- `datapack.json`: exactly `network.json`, `station-exits.json`, `tripozo-names.json`; no `cities` key. Its size is about the old one (319 KB at v2).
- `datapack-2.json`: the same three plus one `city-<city>.json` per city file.
- Check with this, from a clone (it reads packs only, no key):

```
python3 -I - <<'PY'
import json, base64
for name in ("datapack.json", "datapack-2.json"):
    e = json.load(open(name)); m = json.loads(base64.b64decode(e["manifest"]))
    print(name, e["keyID"], m["dataVersion"], sorted(e["files"]), m.get("cities"))
a, b = (json.load(open(n))["files"] for n in ("datapack.json", "datapack-2.json"))
print("Delhi bytes equal:", all(a[n] == b[n] for n in a))
PY
```

On devices:
- A 1.2.x phone: Settings > Metro data > Update installs the new version or says it is up to date.
- A 1.5 phone: the same, from `datapack-2.json`. Cities stay off unless you enabled one.
- Both raw URLs answer: `https://raw.githubusercontent.com/duckieeeduck/sawaari-data/main/datapack.json` and `.../datapack-2.json`.

## How the `datapack.json` claim was checked

[Local test, throwaway Ed25519 key generated for the run, never the real key.] The `Build and sign` step was extracted from `main` (today's workflow) and from this branch and run side by side on identical inputs and the same previous pack. Six runs chained: first run; second run with a summary (this branch then reads `datapack-2.json` as `--previous`); a city file present and not enabled; the city enabled; a later Delhi-only run; the city disabled. After every run `datapack.json` from the two workflows was byte-identical (`cmp`). Ed25519 signing is deterministic, so signatures match too. In the same runs `datapack-2.json` carried the city file, had no `cities` key until the city was enabled, and held Delhi bytes equal to `datapack.json`. The Commit step (`git push`) was not run.
