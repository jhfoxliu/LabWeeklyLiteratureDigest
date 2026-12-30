"""Local setup only. Do not run in Actions. No key material in argv, stdout or Git."""
import argparse
from getpass import GetPassWarning, getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import warnings

from pyrage import passphrase, x25519
from memory_adjustment import policy
from private_store import json_bytes, seal


REPO = Path(__file__).resolve().parents[1]
ENVIRONMENTS = {
    "feedback-vault": ("FEEDBACK_PRIVATE_KEY", "PREFERENCE_PUBLIC_KEY"),
    "preference-vault": ("PREFERENCE_PRIVATE_KEY",),
}


def outside(path):
    path = path.expanduser().resolve()
    if path.is_relative_to(REPO):
        raise SystemExit("Use a private location outside this repository.")
    return path


def gh(*args, data=None):
    return subprocess.run(["gh", *args], check=True, input=data, stdout=subprocess.PIPE,
                          env={k: v for k, v in os.environ.items() if k != "GH_DEBUG"}).stdout


def initialize(repo, backup):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", repo):
        raise SystemExit("Expected owner/repository")
    backup = outside(backup)
    public = backup.with_suffix(".pub")
    if backup.suffix != ".age" or backup.exists() or public.exists():
        raise SystemExit("Use a new backup path ending in .age. Never overwrite an existing backup.")
    for env, names in ENVIRONMENTS.items():
        existing = json.loads(gh("secret", "list", "--env", env, "--repo", repo, "--json", "name"))
        if set(names).intersection(row["name"] for row in existing):
            raise SystemExit("Vault secrets already exist. Refusing to replace keys.")
    warnings.simplefilter("error", GetPassWarning)
    password = getpass("New backup passphrase: ")
    if len(password) < 16 or password != getpass("Confirm passphrase: "):
        raise SystemExit("Passphrases must match and have at least 16 characters.")
    feedback, prefs = x25519.Identity.generate(), x25519.Identity.generate()
    keys = dict(FEEDBACK_PRIVATE_KEY=str(feedback), PREFERENCE_PRIVATE_KEY=str(prefs),
                PREFERENCE_PUBLIC_KEY=str(prefs.to_public()))
    backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with backup.open("xb") as stream:
        stream.write(passphrase.encrypt(json_bytes(keys), password))
    if json.loads(passphrase.decrypt(backup.read_bytes(), password)) != keys:
        raise SystemExit("Backup verification failed.")
    with public.open("x", encoding="ascii") as stream:
        stream.write(keys["PREFERENCE_PUBLIC_KEY"] + "\n")
    for env, names in ENVIRONMENTS.items():
        for name in names:
            gh("secret", "set", name, "--repo", repo, "--env", env, data=keys[name].encode("ascii"))
    print("Vault secrets configured. Memory adjustment was not enabled.")


def encrypt_profile(path, public):
    profile = policy(json.loads(outside(path).read_bytes()))
    blob = seal(json_bytes(profile), public.expanduser().read_text("ascii").strip())
    target = REPO / "config/preferences.json.age"
    if target.is_symlink():
        raise SystemExit("Invalid target.")
    target.write_bytes(blob)
    print("Encrypted config/preferences.json.age")


def main():
    if os.getenv("GITHUB_ACTIONS"):
        raise SystemExit("Run locally on a trusted machine.")
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--repo", required=True)
    init.add_argument("--backup", required=True, type=Path)
    profile = commands.add_parser("encrypt")
    profile.add_argument("--input", type=Path, required=True)
    profile.add_argument("--public", type=Path, required=True)
    args = cli.parse_args()
    if args.command == "init":
        if not sys.stdin.isatty():
            raise SystemExit("An interactive terminal is required.")
        initialize(args.repo, args.backup)
    else:
        encrypt_profile(args.input, args.public)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Vault setup failed. Check files, credentials and environments. Keep any backup.") from None
