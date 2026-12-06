#!/usr/bin/env python3
"""Builds and signs a Sawaari data pack (datapack.json). See docs/data-pack.md.

  python3 -I scripts/build_data_pack.py --network data/network.json --data-version 2 --date 2026-10-14 \\
      --key ~/sawaari-datapack-key.pem --key-id k1 --out datapack.json [--summary "..."] [--previous old.json]

Every pack is a whole snapshot (the app refuses one without network.json, station-exits.json and
tripozo-names.json): --exits and --tripozo default to the bundled files, and --hours (default data/hours.json)
is written into network.json under "hours". --previous <last published datapack.json> keeps each file's
version where its bytes did not change; a changed or new file gets --data-version. See docs/r8/DATA.md.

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


def build(args):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        raise BuildError("--date must be yyyy-mm-dd")
    datetime.date.fromisoformat(args.date)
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

    # Each file's own version: unchanged since --previous keeps its version, anything else is this pack's.
    previous = {}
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
    dates = {"network.json": network.get("asOf"), "station-exits.json": (exits or {}).get("asOf")}

    key_path = check_key_outside_repo(args.key)
    manifest = {
        "schemaVersion": SCHEMA_VERSION,
        "dataVersion": args.data_version,
        "date": args.date,
        "files": [],
    }
    for name in sorted(files):
        digest = sha256_hex(files[name])
        old = previous.get(name)
        entry = {"name": name, "sha256": digest, "bytes": len(files[name]),
                 "version": old[1] if old and old[0] == digest else args.data_version}
        if dates.get(name) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(dates[name])):
            entry["asOf"] = dates[name]
        manifest["files"].append(entry)
    if args.summary:
        manifest["summary"] = args.summary
    if args.min_app_build is not None:
        manifest["minAppBuild"] = args.min_app_build
    for name, data in files.items():
        if len(data) > MAX_FILE:
            raise BuildError(f"{name} is over the 15 MB file cap")
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signature, raw_public = sign(manifest_bytes, key_path)

    envelope = {
        "format": FORMAT,
        "keyID": args.key_id,
        "manifest": base64.b64encode(manifest_bytes).decode("ascii"),
        "signature": base64.b64encode(signature).decode("ascii"),
        "files": {name: base64.b64encode(data).decode("ascii") for name, data in files.items()},
    }
    out_bytes = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(out_bytes) > MAX_PACK:
        raise BuildError("the pack is over the 20 MB cap")
    with open(args.out, "wb") as f:
        f.write(out_bytes)

    # Re-read our own output and verify it with the public key this key derives.
    with open(args.out, "rb") as f:
        reread = json.loads(f.read().decode("utf-8"))
    if reread["keyID"] != args.key_id:
        raise BuildError("the written pack carries another key id")
    if not verify(base64.b64decode(reread["manifest"]), base64.b64decode(reread["signature"]), raw_public):
        raise BuildError("the written pack does not verify with its own public key")
    return raw_public, out_bytes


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
        return raw_public, len(pack), sha256_hex(pack)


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
        raw_public, pack = build(args)
        print(f"wrote {args.out} ({len(pack)} bytes, sha256 {sha256_hex(pack)})")
        print("public key (paste into DataPackKeys.production under the key id):")
        print(base64.b64encode(raw_public).decode("ascii"))
        return 0
    except BuildError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
