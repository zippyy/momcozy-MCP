#!/usr/bin/env python3
"""Configure a private BYOK profile on the Docker host; no network requests."""
import argparse
import getpass
import json
import os
from pathlib import Path
import tempfile
import warnings

from llm_inference import PRESETS, ID, parse_settings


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
    parser.add_argument("--model", required=True)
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
    except (ValueError, OSError, TypeError, KeyError, getpass.GetPassWarning):
        raise SystemExit("Configuration not saved: check provider options, camera alias, existing keys, and config file permissions.") from None
    print("BYOK profile configured. Restart: docker compose restart momcozy")
    if args.vision:
        print("Vision enabled: provider receives images only with request confirmation or an explicit vision schedule.")
    if args.automatic_interval is not None:
        print("Automatic paid inference enabled for selected camera.")


if __name__ == "__main__":
    main()
