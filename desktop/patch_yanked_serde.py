#!/usr/bin/env python3
"""Patch Telegram Desktop's wallet-engine preparation for a yanked Serde release."""

from pathlib import Path
import sys

PREPARE_ANCHOR = '    git checkout """ + walletEngineRevision + """'
PATCH_MARKER = 'patch_yanked_serde.py" wallet-engine Cargo.toml'
PATCH_COMMAND = r'    python "%GITHUB_WORKSPACE%\wipo\desktop\patch_yanked_serde.py" wallet-engine Cargo.toml'
OLD_SERDE = 'serde = { version = "=1.0.229", features = ["derive"] }'
NEW_SERDE = 'serde = { version = "=1.0.230", features = ["derive"] }'
WALLET_STAGE_OLD = "stage('wallet-engine', "
WALLET_STAGE_NEW_VERSION = "version: 5"
RUST_STAGE_OLD_VERSION = "version: 3."
RUST_STAGE_NEW_VERSION = "version: 5."


def bump_stage_version(source: str, stage_name: str, old: str, new: str) -> tuple[str, bool]:
    """Bump only the version line inside a named prepare.py stage block."""
    marker = f"stage('{stage_name}', "
    if source.count(marker) != 1:
        raise RuntimeError(f"Could not uniquely locate {stage_name} stage")
    start = source.index(marker)
    end = source.find("\nstage(", start + len(marker))
    if end == -1:
        end = len(source)
    block = source[start:end]
    if new in block:
        return source, False
    if block.count(old) != 1:
        raise RuntimeError(f"Could not uniquely locate {stage_name} version")
    updated = block.replace(old, new, 1)
    return source[:start] + updated + source[end:], True


def patch_prepare_script(path: Path) -> bool:
    """Install the Windows-only manifest fix and invalidate affected stage caches."""
    source = path.read_text(encoding="utf-8")
    changed = False

    if PATCH_MARKER not in source:
        if source.count(PREPARE_ANCHOR) != 1:
            raise RuntimeError("Could not uniquely locate the wallet-engine checkout in prepare.py")
        insertion = "\nwin:\n" + PATCH_COMMAND + "\nwin_mac:"
        source = source.replace(PREPARE_ANCHOR, PREPARE_ANCHOR + insertion, 1)
        changed = True
    elif source.count(PATCH_MARKER) != 1:
        raise RuntimeError("Serde patch hook appears more than once in prepare.py")

    source, bumped_wallet = bump_stage_version(
        source, "wallet-engine", "version: 3\n", "version: 5\n"
    )
    source, bumped_rust = bump_stage_version(
        source, "tdesktop_rust", RUST_STAGE_OLD_VERSION, RUST_STAGE_NEW_VERSION
    )
    changed = changed or bumped_wallet or bumped_rust

    if changed:
        path.write_text(source, encoding="utf-8", newline="\n")
    return changed


def patch_wallet_engine_manifest(path: Path) -> bool:
    """Replace yanked Serde pins across the complete wallet-engine workspace."""
    root = path if path.is_dir() else path.parent
    if not root.is_dir():
        raise FileNotFoundError(f"wallet-engine workspace does not exist: {root}")

    # Cargo resolves the root crate together with its active workspace members.
    # Patch every manifest in the checkout (including excluded tools/examples) so
    # another workspace command cannot reintroduce the yanked exact dependency.
    ignored_dirs = {".git", "target"}
    manifests = sorted(
        manifest
        for manifest in root.rglob("Cargo.toml")
        if not any(part in ignored_dirs for part in manifest.relative_to(root).parts)
    )
    if not manifests:
        raise RuntimeError(f"No Cargo.toml files found in wallet-engine workspace: {root}")

    replacements = 0
    changed_files = 0
    for manifest in manifests:
        source = manifest.read_text(encoding="utf-8")
        count = source.count(OLD_SERDE)
        if count:
            manifest.write_text(
                source.replace(OLD_SERDE, NEW_SERDE),
                encoding="utf-8",
                newline="\\n",
            )
            replacements += count
            changed_files += 1

    # These three manifests are the root crate and the two active workspace
    # dependencies. Fail loudly if upstream changes their dependency layout.
    required_manifests = (
        root / "Cargo.toml",
        root / "crates" / "ton-connect-client" / "Cargo.toml",
        root / "crates" / "ton-connect-core" / "Cargo.toml",
    )
    for manifest in required_manifests:
        if not manifest.is_file():
            raise RuntimeError(f"Required wallet-engine manifest is missing: {manifest}")
        source = manifest.read_text(encoding="utf-8")
        if OLD_SERDE in source or NEW_SERDE not in source:
            raise RuntimeError(
                f"Expected wallet-engine Serde pin to be updated in {manifest}"
            )

    print(
        f"Updated {replacements} Serde pin(s) across {changed_files} Cargo.toml file(s)."
        if replacements else "All wallet-engine Cargo.toml files already use serde 1.0.230."
    )
    return replacements > 0


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        raise SystemExit("Usage: patch_yanked_serde.py <prepare|wallet-engine> <file-path>")

    mode, raw_path = argv[1:]
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"Expected file does not exist: {path}")

    if mode == "prepare":
        changed = patch_prepare_script(path)
        print(
            "Patched wallet-engine Serde preparation and affected cache versions."
            if changed else "Wallet-engine Serde preparation is already patched."
        )
    elif mode == "wallet-engine":
        changed = patch_wallet_engine_manifest(path)
        print(
            "Updated wallet-engine to serde 1.0.230."
            if changed else "wallet-engine already uses serde 1.0.230."
        )
    else:
        raise SystemExit(f"Unknown patch mode: {mode}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
