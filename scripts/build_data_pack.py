#!/usr/bin/env python3
"""Builds and signs a Sawaari data pack (datapack.json). See docs/data-pack.md.

  python3 -I scripts/build_data_pack.py --network data/network.json --data-version 2 --date 2026-10-14 \\
      --key ~/sawaari-datapack-key.pem --key-id k1 --out datapack.json [--summary "..."] [--previous old.json]

Every pack is a whole snapshot (the app refuses one without network.json, station-exits.json and
tripozo-names.json): --exits and --tripozo default to the bundled files, and --hours (default data/hours.json)
is written into network.json under "hours". --switch-off NAME (repeatable; ask, liveActivity, nearbyPlaces, cardScanner) writes the manifest's remote switches
(docs/PIPELINE.md section 4): only the named features are off, every other one stays on, and the switches are signed
with the rest of the manifest. --previous <last published datapack.json> keeps each file's
version where its bytes did not change; a changed or new file gets --data-version. See docs/r8/DATA.md.

City files (Sawaari 1.5, docs/data-pack.md section 7): --city <city>=<path> (repeatable) adds city-<city>.json to the pack,
--enable-city / --disable-city <city> write the signed manifest.cities map, --drop-city <city> (only together with
--disable-city) stops carrying a city's file forward, and --legacy-out <path> also writes the Delhi-only pack for apps up to
1.2.1 (no city file, no `cities` key, the same Delhi file bytes, the same dataVersion). --out is then the city pack
(datapack-2.json, read by 1.5). With --previous, every city file and city switch of the previous pack is carried forward
unless replaced or dropped. Without any of these options the output is byte-identical to what this script wrote before.

The pack format is fixed by MetroCore/Sources/MetroCore/DataPack.swift:
  envelope {format, keyID, manifest (base64 of the manifest bytes), signature (base64 Ed25519 over those bytes),
            files {name: base64}}; the manifest lists each file with its SHA-256 and byte count.

The private key is read from a path outside this repository and is never written anywhere.
Signing uses Python's `cryptography` when importable, else the `openssl` command (set OPENSSL to choose the binary).
--selftest builds a pack from the bundled files with a throwaway key and verifies it, including a tampered copy.
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
FORMAT = "sawaari-datapack/1"
SCHEMA_VERSION = 1
MAX_PACK = 20 * 1024 * 1024
MAX_FILE = 15 * 1024 * 1024
BUNDLED = ROOT / "MetroCore" / "Sources" / "MetroCore" / "Resources"
HOURS = ROOT / "data" / "hours.json"
TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")
DAY = re.compile(r"\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])")

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    HAVE_CRYPTOGRAPHY = True
except ImportError:
    HAVE_CRYPTOGRAPHY = False


class BuildError(Exception):
    pass


# The non-Delhi cities a pack may carry (MetroCore MetroCity); keep in step with it. Delhi is never a city file.
CITIES = ("mumbai", "bengaluru", "hyderabad", "chennai", "kolkata")
CITY_SWITCHES = ("enabled", "disabled")
# [Inference: ENGINE 6.3 expects a simplified city file under 1 MB] only a note, never a refusal.
CITY_NOTE_BYTES = 1024 * 1024


def city_file_name(city):
    return f"city-{city}.json"


# Remote switches the app reads (MetroCore FeatureSwitches); keep in step with its CodingKeys.
SWITCHES = ("ask", "liveActivity", "nearbyPlaces", "cardScanner")


def openssl_hint(detail):
    return (f"{detail}\nThis openssl may not support Ed25519 (macOS ships LibreSSL). Install OpenSSL 3 "
            "(brew install openssl@3) and run again with OPENSSL=\"$(brew --prefix openssl@3)/bin/openssl\", "
            "or install the Python package `cryptography`.")


def openssl_bin():
    return os.environ.get("OPENSSL") or shutil.which("openssl") or "openssl"


def run_openssl(args, **kwargs):
    try:
        return subprocess.run([openssl_bin()] + args, check=True, capture_output=True, **kwargs)
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        stderr = getattr(error, "stderr", b"") or b""
        raise BuildError(openssl_hint(f"openssl failed: {stderr.decode(errors='replace').strip() or error}"))


def check_key_outside_repo(key_path):
    resolved = pathlib.Path(key_path).expanduser().resolve()
    if ROOT == resolved or ROOT in resolved.parents:
        raise BuildError(f"refusing a signing key inside the repository ({resolved}); keep it in your home folder")
    return resolved


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def load_json(path):
    with open(path, "rb") as f:
        raw = f.read()
    try:
        return raw, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BuildError(f"{path} is not JSON: {error}")


def check_hours(hours, line_ids):
    """The same rules as ServiceHoursTable.violations in MetroCore."""
    problems = []
    for field, what in (("lastFromTerminal", "last train"), ("firstWeekday", "first train"),
                        ("firstSunday", "Sunday first train")):
        for line, time in sorted((hours.get(field) or {}).items()):
            if line not in line_ids:
                problems.append(f"hours ({what}) for unknown line {line}")
            if not isinstance(time, str) or not TIME.fullmatch(time):
                problems.append(f"hours ({what}) for {line} is not HH:mm: {time}")
    for field in ("defaultFirstWeekday", "defaultFirstSunday"):
        time = hours.get(field)
        if time is not None and (not isinstance(time, str) or not TIME.fullmatch(time)):
            problems.append(f"hours {field} is not HH:mm: {time}")
    if hours.get("asOf") is not None and not DAY.fullmatch(str(hours["asOf"])):
        problems.append("hours asOf is not yyyy-mm-dd")
    for date, day in sorted((hours.get("specials") or {}).items()):
        if not DAY.fullmatch(date):
            problems.append(f"hours special day is not yyyy-mm-dd: {date}")
        if not str(day.get("name", "")).strip():
            problems.append(f"hours special day {date} has no name")
        times = [day.get(k) for k in ("startsAt", "lastAt") if day.get(k) is not None]
        if not times:
            problems.append(f"hours special day {date} changes no time")
        for time in times:
            if not isinstance(time, str) or not TIME.fullmatch(time):
                problems.append(f"hours special day {date} time is not HH:mm: {time}")
    return problems


def check_data(network, exits, notices, tripozo):
    """The checks this script can make; the app runs the full set on install."""
    problems = []

    def unique(ids, what):
        seen = set()
        for i in ids:
            if i in seen:
                problems.append(f"duplicate {what} id {i}")
            seen.add(i)
        return seen

    stations = unique([s["id"] for s in network.get("stations", [])], "station")
    unique([l["id"] for l in network.get("lines", [])], "line")
    unique([s["id"] for s in network.get("services", [])], "service")
    for service in network.get("services", []):
        for stop in service.get("stations", []):
            if stop not in stations:
                problems.append(f"service {service['id']} stops at unknown station {stop}")
    for segment in network.get("segments", []):
        for end in (segment.get("a"), segment.get("b")):
            if end not in stations:
                problems.append(f"segment ends at unknown station {end}")
    for transfer in network.get("transfers", []):
        if transfer.get("at") not in stations:
            problems.append(f"interchange at unknown station {transfer.get('at')}")
    if exits is not None:
        for record in exits.get("stations", []):
            if record.get("stationID") not in stations:
                problems.append(f"exits recorded for unknown station {record.get('stationID')}")
    if notices is not None and not isinstance(notices.get("notices"), list):
        problems.append("notices.json has no notices array")
    if tripozo is not None and not all(isinstance(v, str) for v in tripozo.values()):
        problems.append("tripozo-names.json must map station ids to strings")
    if tripozo is not None:
        for key in sorted(tripozo):
            if key not in stations:
                problems.append(f"ticket-site name for unknown station {key}")
    if network.get("hours") is not None:
        problems += check_hours(network["hours"], {l["id"] for l in network.get("lines", [])})
    if problems:
        raise BuildError("data checks failed:\n  " + "\n  ".join(problems[:50]))


def stamp_network(network, data_version, hours=None):
    """The packed network.json carries the pack's dataVersion, which the app requires to match the manifest,
    and the hours table when one is given."""
    network = dict(network)
    network["dataVersion"] = data_version
    if hours is not None:
        network["hours"] = hours
    return json.dumps(network, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def sign(manifest_bytes, key_path):
    if HAVE_CRYPTOGRAPHY:
        with open(key_path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise BuildError("the key file is not an Ed25519 private key")
        signature = key.sign(manifest_bytes)
        raw_public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return signature, raw_public
    with tempfile.TemporaryDirectory(prefix="sawaari-sign-") as tmp:
        manifest_path = os.path.join(tmp, "manifest.bin")
        sig_path = os.path.join(tmp, "manifest.sig")
        pub_path = os.path.join(tmp, "public.der")
        with open(manifest_path, "wb") as f:
            f.write(manifest_bytes)
        run_openssl(["pkeyutl", "-sign", "-rawin", "-inkey", str(key_path), "-in", manifest_path, "-out", sig_path])
        with open(sig_path, "rb") as f:
            signature = f.read()
        der = run_openssl(["pkey", "-in", str(key_path), "-pubout", "-outform", "DER"]).stdout
        return signature, der[-32:]


def verify(manifest_bytes, signature, raw_public):
    if HAVE_CRYPTOGRAPHY:
        try:
            Ed25519PublicKey.from_public_bytes(raw_public).verify(signature, manifest_bytes)
            return True
        except Exception:
            return False
    with tempfile.TemporaryDirectory(prefix="sawaari-verify-") as tmp:
        der_path = os.path.join(tmp, "public.der")
        pem_path = os.path.join(tmp, "public.pem")
        msg_path = os.path.join(tmp, "manifest.bin")
        sig_path = os.path.join(tmp, "manifest.sig")
        # Ed25519 SubjectPublicKeyInfo is a fixed 12-byte prefix before the 32 raw bytes.
        with open(der_path, "wb") as f:
            f.write(bytes.fromhex("302a300506032b6570032100") + raw_public)
        run_openssl(["pkey", "-pubin", "-inform", "DER", "-in", der_path, "-out", pem_path])
        with open(msg_path, "wb") as f:
            f.write(manifest_bytes)
        with open(sig_path, "wb") as f:
            f.write(signature)
        result = subprocess.run([openssl_bin(), "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", pem_path,
                                 "-in", msg_path, "-sigfile", sig_path], capture_output=True)
        return result.returncode == 0


def known_city(name, option):
    if name not in CITIES:
        raise BuildError(f"{option}: unknown city '{name}' (known: {', '.join(CITIES)}; Delhi is not a city file)")
    return name


def check_city_file(city, raw, source):
    """What this script can check about a city file; the app and the CI gate run the full set. Returns the parsed file."""
    name = city_file_name(city)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BuildError(f"{source} is not JSON: {error}")
    if not isinstance(data, dict):
        raise BuildError(f"{source} is not a city file (a JSON object)")
    word = data.get("city")
    if word != city:
        raise BuildError(f"{name} would hold a file whose city is {word!r}, not '{city}' ({source})")
    version = data.get("dataVersion")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise BuildError(f"{source} has no integer dataVersion of at least 1")
    problems = []
    stations = set()
    for station in data.get("stations") or []:
        if station.get("id") in stations:
            problems.append(f"duplicate station id {station.get('id')}")
        stations.add(station.get("id"))
    for service in data.get("services") or []:
        for stop in service.get("stations") or []:
            if stop not in stations:
                problems.append(f"service {service.get('id')} stops at unknown station {stop}")
    for segment in data.get("segments") or []:
        for end in (segment.get("a"), segment.get("b")):
            if end not in stations:
                problems.append(f"segment ends at unknown station {end}")
    for transfer in data.get("transfers") or []:
        if transfer.get("at") not in stations:
            problems.append(f"interchange at unknown station {transfer.get('at')}")
    if not stations:
        problems.append("no stations")
    if problems:
        raise BuildError(f"{source} failed the city file checks:\n  " + "\n  ".join(problems[:50]))
    return data


def read_city_arguments(args):
    """--city <city>=<path>: {city: raw bytes}."""
    cities = {}
    for spec in getattr(args, "city", None) or []:
        city, separator, path = str(spec).partition("=")
        if not separator or not city or not path:
            raise BuildError(f"--city expects <city>=<path>, got '{spec}'")
        known_city(city, "--city")
        if city in cities:
            raise BuildError(f"--city {city} given twice")
        try:
            raw = pathlib.Path(path).read_bytes()
        except OSError as error:
            raise BuildError(f"--city {city}: cannot read {path}: {error}")
        check_city_file(city, raw, path)
        cities[city] = raw
    return cities


def read_city_switches(args):
    """(enable, disable, drop) as sets of known cities, with the combinations the app cannot make sense of refused."""
    sets = []
    for option, attribute in (("--enable-city", "enable_city"), ("--disable-city", "disable_city"),
                              ("--drop-city", "drop_city")):
        sets.append({known_city(name, option) for name in getattr(args, attribute, None) or []})
    enable, disable, drop = sets
    both = sorted(enable & disable)
    if both:
        raise BuildError(f"{', '.join(both)} cannot be both --enable-city and --disable-city")
    undisabled = sorted(drop - disable)
    if undisabled:
        raise BuildError(f"--drop-city {', '.join(undisabled)} needs --disable-city for the same city: a dropped city file "
                         "must be switched off, or the app would roll the city back to an older bundled copy")
    return enable, disable, drop


def previous_cities(old, old_manifest, entries):
    """City files and switches the previous pack carried: ({city: raw bytes}, {city: 'enabled'|'disabled'})."""
    files = {}
    for city in CITIES:
        name = city_file_name(city)
        if name not in entries:
            continue
        try:
            raw = base64.b64decode(old["files"][name], validate=True)
        except (KeyError, ValueError) as error:
            raise BuildError(f"--previous lists {name} but does not carry it: {error}")
        if sha256_hex(raw) != entries[name][0]:
            raise BuildError(f"--previous: {name} does not match its manifest hash")
        files[city] = raw
    switches = old_manifest.get("cities") or {}
    if not isinstance(switches, dict) or any(k not in CITIES or v not in CITY_SWITCHES for k, v in switches.items()):
        raise BuildError("--previous carries a malformed cities map")
    return files, dict(switches)


def build(args):
    """Builds the pack(s). Returns (raw public key, bytes of the --out pack)."""
    result = build_packs(args)
    return result["raw_public"], result["out_bytes"]


def build_packs(args):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        raise BuildError("--date must be yyyy-mm-dd")
    datetime.date.fromisoformat(args.date)
    legacy_out = getattr(args, "legacy_out", None)
    if legacy_out and pathlib.Path(legacy_out).resolve() == pathlib.Path(args.out).resolve():
        raise BuildError("--legacy-out must be a different file from --out")
    raw_network, network = load_json(args.network)
    base_version = network.get("dataVersion") or 0
    if args.data_version < base_version or (args.data_version == base_version and not args.allow_equal):
        raise BuildError(f"--data-version {args.data_version} must exceed the built-in dataVersion {base_version}")
    exits = notices = tripozo = None
    files = {}
    hours = None
    if args.hours:
        _, hours = load_json(args.hours)
        network = dict(network)
        network["hours"] = hours
    if args.exits:
        raw, exits = load_json(args.exits)
        files["station-exits.json"] = raw
    if args.notices:
        raw, notices = load_json(args.notices)
        files["notices.json"] = raw
    if args.tripozo:
        raw, tripozo = load_json(args.tripozo)
        files["tripozo-names.json"] = raw
    check_data(network, exits, notices, tripozo)
    files["network.json"] = stamp_network(network, args.data_version, hours)
    for required in ("network.json", "station-exits.json", "tripozo-names.json"):
        if required not in files:
            raise BuildError(f"a pack must carry {required} (the app refuses a partial pack)")
    delhi_files = dict(files)

    # City files and switches (Sawaari 1.5). Nothing here runs unless a city option is given or --previous carries one.
    given = read_city_arguments(args)
    enable, disable, drop = read_city_switches(args)
    clash = sorted(set(given) & drop)
    if clash:
        raise BuildError(f"--drop-city {', '.join(clash)} contradicts --city for the same city")

    # Each file's own version: unchanged since --previous keeps its version, anything else is this pack's.
    previous = {}
    carried, cities = {}, {}
    if args.previous:
        _, old = load_json(args.previous)
        try:
            old_manifest = json.loads(base64.b64decode(old["manifest"]).decode("utf-8"))
        except (KeyError, ValueError) as error:
            raise BuildError(f"--previous is not a data pack: {error}")
        if old_manifest.get("dataVersion", 0) >= args.data_version:
            raise BuildError("--data-version must exceed the --previous pack's dataVersion")
        for entry in old_manifest.get("files", []):
            previous[entry["name"]] = (entry["sha256"], entry.get("version") or old_manifest["dataVersion"])
        carried, cities = previous_cities(old, old_manifest, previous)
        absent = sorted(city for city in drop if city not in carried)
        if absent:
            raise BuildError(f"--drop-city {', '.join(absent)}: the --previous pack carries no file for it")
    elif drop:
        raise BuildError(f"--drop-city {', '.join(sorted(drop))} needs --previous (there is nothing to drop)")
    # Carried forward unless replaced or dropped; a given file replaces.
    for city, raw in carried.items():
        if city not in given and city not in drop:
            files[city_file_name(city)] = raw
    for city, raw in given.items():
        files[city_file_name(city)] = raw
    cities.update({city: "enabled" for city in enable})
    cities.update({city: "disabled" for city in disable})
    dates = {"network.json": network.get("asOf"), "station-exits.json": (exits or {}).get("asOf")}

    key_path = check_key_outside_repo(args.key)
    off = sorted(set(getattr(args, "switch_off", None) or []))
    unknown = [name for name in off if name not in SWITCHES]
    if unknown:
        raise BuildError(f"unknown switch {', '.join(unknown)} (known: {', '.join(SWITCHES)})")

    def write_pack(path, pack_files, pack_cities):
        manifest = {
            "schemaVersion": SCHEMA_VERSION,
            "dataVersion": args.data_version,
            "date": args.date,
            "files": [],
        }
        for name in sorted(pack_files):
            digest = sha256_hex(pack_files[name])
            old_entry = previous.get(name)
            entry = {"name": name, "sha256": digest, "bytes": len(pack_files[name]),
                     "version": old_entry[1] if old_entry and old_entry[0] == digest else args.data_version}
            if dates.get(name) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(dates[name])):
                entry["asOf"] = dates[name]
            manifest["files"].append(entry)
        if args.summary:
            manifest["summary"] = args.summary
        if args.min_app_build is not None:
            manifest["minAppBuild"] = args.min_app_build
        if off:
            # Only `false` turns a feature off in the app (MetroCore FeatureSwitches); absent keys stay on.
            manifest["switches"] = {name: False for name in off}
        if pack_cities:
            manifest["cities"] = {city: pack_cities[city] for city in sorted(pack_cities)}
        for name, data in pack_files.items():
            if len(data) > MAX_FILE:
                raise BuildError(f"{name} is over the 15 MB file cap")
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        signature, raw_public = sign(manifest_bytes, key_path)

        envelope = {
            "format": FORMAT,
            "keyID": args.key_id,
            "manifest": base64.b64encode(manifest_bytes).decode("ascii"),
            "signature": base64.b64encode(signature).decode("ascii"),
            "files": {name: base64.b64encode(data).decode("ascii") for name, data in pack_files.items()},
        }
        out_bytes = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(out_bytes) > MAX_PACK:
            raise BuildError("the pack is over the 20 MB cap")
        with open(path, "wb") as f:
            f.write(out_bytes)

        # Re-read our own output and verify it with the public key this key derives.
        with open(path, "rb") as f:
            reread = json.loads(f.read().decode("utf-8"))
        if reread["keyID"] != args.key_id:
            raise BuildError("the written pack carries another key id")
        if not verify(base64.b64decode(reread["manifest"]), base64.b64decode(reread["signature"]), raw_public):
            raise BuildError("the written pack does not verify with its own public key")
        return raw_public, out_bytes, manifest

    raw_public, out_bytes, manifest = write_pack(args.out, files, cities)
    result = {"raw_public": raw_public, "out_bytes": out_bytes, "manifest": manifest, "legacy_bytes": None}
    if legacy_out:
        # Delhi files only and no `cities` key: what apps up to 1.2.1 read. Same dataVersion, key and Delhi bytes.
        _, result["legacy_bytes"], _ = write_pack(legacy_out, delhi_files, None)
    return result


def selftest():
    with tempfile.TemporaryDirectory(prefix="sawaari-selftest-") as tmp:
        key_path = os.path.join(tmp, "test-key.pem")
        if HAVE_CRYPTOGRAPHY:
            key = Ed25519PrivateKey.generate()
            with open(key_path, "wb") as f:
                f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
        else:
            run_openssl(["genpkey", "-algorithm", "ed25519", "-out", key_path])
        network = BUNDLED / "network.json"
        out = os.path.join(tmp, "datapack.json")
        ns = argparse.Namespace(network=network, exits=BUNDLED / "station-exits.json",
                                notices=None, tripozo=BUNDLED / "tripozo-names.json", hours=HOURS, previous=None,
                                data_version=2, date="2026-10-14", key=key_path, key_id="k1", out=out,
                                summary="Selftest pack", min_app_build=None, allow_equal=False)
        raw_public, pack = build(ns)
        envelope = json.loads(pack.decode("utf-8"))
        manifest = base64.b64decode(envelope["manifest"])
        signature = base64.b64decode(envelope["signature"])
        if not verify(manifest, signature, raw_public):
            raise BuildError("selftest: the good pack does not verify")
        tampered = bytearray(manifest)
        tampered[len(tampered) // 2] ^= 0x01
        if verify(bytes(tampered), signature, raw_public):
            raise BuildError("selftest: a tampered manifest verified")
        selftest_city_pack(tmp, ns)
        return raw_public, len(pack), sha256_hex(pack)


def selftest_city_pack(tmp, base):
    """A city pack and its Delhi-only twin from a tiny made-up city file (EXAMPLE ONLY, not data for any city)."""
    city = {"city": "hyderabad", "engine": 1, "dataVersion": 1,
            "stations": [{"id": "HYD:a"}, {"id": "HYD:b"}],
            "services": [{"id": "HYD:red", "line": "HYD:red", "stations": ["HYD:a", "HYD:b"]}],
            "segments": [{"a": "HYD:a", "b": "HYD:b", "min": 2.0}], "transfers": []}
    city_path = os.path.join(tmp, "city-hyderabad.json")
    with open(city_path, "w", encoding="utf-8") as f:
        json.dump(city, f)
    out, legacy = os.path.join(tmp, "datapack-2.json"), os.path.join(tmp, "datapack-legacy.json")
    values = dict(vars(base), out=out, legacy_out=legacy, city=[f"hyderabad={city_path}"], enable_city=["hyderabad"])
    raw_public, _ = build(argparse.Namespace(**values))
    packs = []
    for path in (out, legacy):
        with open(path, "rb") as f:
            envelope = json.loads(f.read().decode("utf-8"))
        manifest_bytes = base64.b64decode(envelope["manifest"])
        if not verify(manifest_bytes, base64.b64decode(envelope["signature"]), raw_public):
            raise BuildError(f"selftest: {path} does not verify")
        packs.append((envelope, json.loads(manifest_bytes)))
    (city_pack, city_manifest), (legacy_pack, legacy_manifest) = packs
    if "city-hyderabad.json" not in city_pack["files"] or city_manifest.get("cities") != {"hyderabad": "enabled"}:
        raise BuildError("selftest: the city pack does not carry the city")
    if "cities" in legacy_manifest or any(name.startswith("city-") for name in legacy_pack["files"]):
        raise BuildError("selftest: the Delhi-only pack carries a city")
    if legacy_manifest["dataVersion"] != city_manifest["dataVersion"] or any(
            legacy_pack["files"][name] != city_pack["files"][name] for name in legacy_pack["files"]):
        raise BuildError("selftest: the two packs disagree on Delhi")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--network", type=pathlib.Path)
    parser.add_argument("--exits", type=pathlib.Path, default=BUNDLED / "station-exits.json",
                        help="station-exits.json with places (default: the bundled one; build_places.py output for new places)")
    parser.add_argument("--notices", type=pathlib.Path)
    parser.add_argument("--tripozo", type=pathlib.Path, default=BUNDLED / "tripozo-names.json")
    parser.add_argument("--hours", type=pathlib.Path, default=HOURS, help="train hours table (default: data/hours.json)")
    parser.add_argument("--previous", type=pathlib.Path, help="the last published datapack.json, for per-file versions")
    parser.add_argument("--data-version", type=int, dest="data_version")
    parser.add_argument("--date")
    parser.add_argument("--key", type=pathlib.Path)
    parser.add_argument("--key-id", default="k1", dest="key_id")
    parser.add_argument("--out", type=pathlib.Path)
    parser.add_argument("--summary")
    parser.add_argument("--min-app-build", type=int, dest="min_app_build")
    parser.add_argument("--switch-off", action="append", dest="switch_off", metavar="NAME",
                        help="turn a feature off for everyone: " + ", ".join(SWITCHES) + " (repeatable)")
    parser.add_argument("--city", action="append", metavar="CITY=PATH",
                        help="add a city file as city-<city>.json (repeatable): " + ", ".join(CITIES))
    parser.add_argument("--enable-city", action="append", dest="enable_city", metavar="CITY",
                        help="write the signed manifest switch cities[CITY] = enabled (repeatable)")
    parser.add_argument("--disable-city", action="append", dest="disable_city", metavar="CITY",
                        help="write cities[CITY] = disabled; takes effect at the next launch after install (repeatable)")
    parser.add_argument("--drop-city", action="append", dest="drop_city", metavar="CITY",
                        help="stop carrying the --previous pack's city file for CITY; needs --disable-city for the same city")
    parser.add_argument("--legacy-out", type=pathlib.Path, dest="legacy_out",
                        help="also write the Delhi-only pack (datapack.json, read by apps up to 1.2.1); --out is then the city pack")
    parser.add_argument("--allow-equal", action="store_true", dest="allow_equal",
                        help="tests only: allow --data-version equal to the built-in dataVersion")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.selftest:
            _, size, digest = selftest()
            print(f"selftest OK: pack of {size} bytes, sha256 {digest}; tampered copy refused")
            return 0
        missing = [name for name, value in [("--network", args.network), ("--data-version", args.data_version),
                                             ("--date", args.date), ("--key", args.key), ("--out", args.out)]
                   if value in (None, "")]
        if missing:
            parser.error("missing " + ", ".join(missing))
        result = build_packs(args)
        raw_public, pack = result["raw_public"], result["out_bytes"]
        print(f"wrote {args.out} ({len(pack)} bytes, sha256 {sha256_hex(pack)})")
        for entry in result["manifest"]["files"]:
            if entry["name"] in {city_file_name(city) for city in CITIES}:
                note = "  [over 1 MB: expected a simplified file]" if entry["bytes"] > CITY_NOTE_BYTES else ""
                print(f"  {entry['name']}: {entry['bytes']} bytes, sha256 {entry['sha256']}, version {entry['version']}{note}")
        if result["manifest"].get("cities"):
            print("  cities: " + ", ".join(f"{k}={v}" for k, v in result["manifest"]["cities"].items()))
        if result["legacy_bytes"] is not None:
            print(f"wrote {args.legacy_out} ({len(result['legacy_bytes'])} bytes, sha256 {sha256_hex(result['legacy_bytes'])}; Delhi only)")
        print("public key (paste into DataPackKeys.production under the key id):")
        print(base64.b64encode(raw_public).decode("ascii"))
        return 0
    except BuildError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
