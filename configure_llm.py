#!/usr/bin/env python3
"""Configure private BYOK profiles; subscription imports fetch model lists only."""
import argparse
import getpass
import json
import os
from pathlib import Path
import tempfile
import warnings

from llm_inference import PRESETS, ID, parse_settings
from llm_catalog import (PLAN_URLS, PLAN_ALIASES, CatalogError, fetch_catalog,
                         catalog_models, subscription_profiles, replace_subscription)


def private_read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("Private file missing or not mode 600")
    return path.read_text()


def atomic_write(path, text):
    if path.is_symlink():
        raise ValueError("Refusing symlink")
    fd, tmp = tempfile.mkstemp(prefix=".llm-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=PRESETS, required=True)
    parser.add_argument("--model", help="Exact model; omit to import all GOAT/Go subscription models")
    parser.add_argument("--profile", help="Defaults to provider name")
    parser.add_argument("--camera", required=True)
    parser.add_argument("--protocol", choices=("chat", "responses", "messages", "gemini"))
    parser.add_argument("--base-url", help="Custom provider base URL including API version")
    parser.add_argument("--no-key", action="store_true", help="Only for a private custom endpoint")
    parser.add_argument("--allow-insecure-local", action="store_true")
    parser.add_argument("--vision", action="store_true", help="Allow provider to receive camera snapshots")
    parser.add_argument("--image-scope", choices=("region", "full"), default="region")
    parser.add_argument("--automatic-interval", type=int, help="Enable repeating paid requests, at least 60 seconds")
    parser.add_argument("--auto-mode", choices=("metadata", "vision"), default="metadata")
    args = parser.parse_args()
    plan = PLAN_ALIASES.get(args.provider, args.provider)
    bulk = args.model is None and plan in PLAN_URLS
    if args.model is None and not bulk:
        parser.error("--model is required except for GOAT/Go subscription imports")
    if bulk and (args.profile or args.protocol or args.base_url or args.no_key
                 or args.allow_insecure_local or args.automatic_interval is not None):
        parser.error("Subscription import selects its own profiles and protocols; manual requests only")
    os.umask(0o077)
    root = Path(__file__).resolve().parent / "config"
    name = args.profile or args.provider
    if not ID.fullmatch(name):
        parser.error("Invalid profile name")
    try:
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise ValueError()
        camera_ids = [c["id"] for c in json.loads(private_read(root / "cameras.json"))["cameras"]]
        if args.camera not in camera_ids:
            raise ValueError()
        path = root / "llm.json"
        raw = json.loads(private_read(path)) if path.exists() or path.is_symlink() else {}
        raw.update(enabled=True)
        raw.setdefault("cameras", [])
        if args.camera not in raw["cameras"]:
            raw["cameras"].append(args.camera)
        raw["allow_images"] = raw.get("allow_images", False) or args.vision
        raw.setdefault("cooldown_seconds", 15)
        if bulk:
            key_file = f"llm-{plan}-key"
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                key = getpass.getpass("Subscription API key (hidden; blank to reuse existing default key): ").strip()
            if not key:
                previous = root / key_file
                if not previous.exists() and not previous.is_symlink():
                    # Old default single-profile setup used the generic name.
                    alias = next(a for a, p in PLAN_ALIASES.items() if p == plan)
                    previous = root / f"llm-{alias}-key"
                key = private_read(previous).strip()
            if not key:
                raise ValueError()
            models = catalog_models(plan, fetch_catalog(plan, key))
            profiles = subscription_profiles(plan, models, args.vision, args.image_scope)
            disabled = replace_subscription(raw, plan, profiles)
            parse_settings(raw, camera_ids, lambda f: key if f == key_file else private_read(root / f))
            atomic_write(root / key_file, key + "\n")
            atomic_write(path, json.dumps(raw, indent=2) + "\n")
            count = sum(v["vision"] for v in profiles.values())
            print(f"{plan}: imported {len(profiles)} chat models ({count} with snapshots enabled).")
            if disabled:
                print(f"Disabled {len(disabled)} schedule(s) for the imported provider family; re-enable explicitly if desired.")
            print("Other providers preserved. No inference requests sent. Restart: docker compose restart momcozy")
            return
        profile = {"provider": args.provider, "model": args.model, "vision": args.vision,
                   "image_scope": args.image_scope}
        if args.protocol:
            profile["protocol"] = args.protocol
        if args.base_url:
            profile["base_url"] = args.base_url
        if args.allow_insecure_local:
            profile["allow_insecure_local"] = True
        if args.no_key:
            profile["no_key"] = True
            key = None
        else:
            profile["api_key_file"] = "llm-" + name + "-key"
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                key = getpass.getpass("Provider API key (hidden; blank to reuse existing key): ").strip()
            if not key:
                key = private_read(root / profile["api_key_file"]).strip()
        raw.setdefault("profiles", {})[name] = profile
        automatic = raw.setdefault("automatic", {})
        if args.automatic_interval is not None:
            automatic[args.camera] = {"profile": name, "mode": args.auto_mode, "interval_seconds": args.automatic_interval}
        elif automatic.get(args.camera, {}).get("profile") == name:
            del automatic[args.camera]
        def read_key(filename):
            return key if key is not None and filename == profile.get("api_key_file") else private_read(root / filename)
        parse_settings(raw, camera_ids, read_key)
        if key is not None:
            atomic_write(root / profile["api_key_file"], key + "\n")
        atomic_write(path, json.dumps(raw, indent=2) + "\n")
    except CatalogError as exc:
        raise SystemExit(f"Configuration not saved: {exc}.") from None
    except (ValueError, OSError, TypeError, KeyError, getpass.GetPassWarning):
        raise SystemExit("Configuration not saved: check provider options, camera alias, existing keys, and config file permissions.") from None
    print("BYOK profile configured. Restart: docker compose restart momcozy")
    if args.vision:
        print("Vision enabled: provider receives images only with request confirmation or an explicit vision schedule.")
    if args.automatic_interval is not None:
        print("Automatic paid inference enabled for selected camera.")


if __name__ == "__main__":
    main()
