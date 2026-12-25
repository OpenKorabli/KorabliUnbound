"""Synchronize res/gui/unbound2 files from the latest MK.RU / MK.RPT build."""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path, PurePosixPath
from urllib.error import URLError

from dspkg_pick import GamePicker
from gamecenter_dl import Client

BACKEND = "lgc"
CHANNELS = ("MK.RU.PRODUCTION", "MK.RPT.PRODUCTION")
CHANNEL_LABELS = {
    "MK.RU.PRODUCTION": "RU",
    "MK.RPT.PRODUCTION": "RPT",
}
RESOURCE_PREFIX = "gui/unbound2/"
TARGET_SUBPATH = Path("res") / "gui" / "unbound2"
LEGACY_SUBPATH = Path("unbound2")
INDEX_FILTERS = ("gui*.idx", "basecontent*.idx", "hotfix*.idx")
DEFAULT_EXTRACTION_CHUNK_SIZE = 32 * 1024 * 1024
TRANSIENT_ERRORS = (OSError, URLError, TimeoutError, EOFError)


def parse_version(version_str: str) -> tuple[int, ...]:
    """Parse a version string into a comparable tuple of integer segments."""
    segments = [int(part) for part in re.findall(r"\d+", version_str)]
    if not segments:
        raise ValueError(f"Cannot parse numeric version from {version_str!r}")
    return tuple(segments)


def _patch_has_dspkg(patch: dict) -> bool:
    return any(
        f.get("name", "").lower().endswith(".dspkg") and f.get("url")
        for f in patch.get("files") or []
    )


def manifest_version(manifest: dict) -> tuple[tuple[int, ...], str]:
    """Extract the highest version tuple and raw string from a manifest."""
    patches = [
        p for p in manifest.get("patches") or []
        if _patch_has_dspkg(p) and (p.get("version_to") or "").strip()
    ]
    preferred = [p for p in patches if (p.get("part") or "").lower() != "locale"]
    candidates = preferred or patches
    if not candidates:
        raise ValueError(f"No valid .dspkg patches with version_to for {manifest.get('app_id')}")
    best_tuple: tuple[int, ...] | None = None
    best_raw = ""
    for patch in candidates:
        raw = patch["version_to"].strip()
        parsed = parse_version(raw)
        if best_tuple is None or parsed > best_tuple:
            best_tuple = parsed
            best_raw = raw
    return best_tuple, best_raw


def _fetch_manifest_with_retry(
    client: Client,
    app_id: str,
    retries: int = 3,
    base_delay: float = 2.0,
) -> dict:
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return client.manifest(app_id)
        except TRANSIENT_ERRORS as exc:
            last_error = exc
            if attempt == retries:
                break
            delay = base_delay * (2 ** (attempt - 1))
            print(
                f"Warning: manifest fetch failed for {app_id} "
                f"(attempt {attempt}/{retries}): {exc}; retrying in {delay:.1f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise RuntimeError(f"Failed to fetch manifest for {app_id}: {last_error}") from last_error


def select_latest_channel(
    client: Client,
    app_selection: str = "auto",
    retries: int = 3,
    base_delay: float = 2.0,
) -> tuple[str, tuple[int, ...], str, dict]:
    """Select the winning channel manifest across RU and RPT."""
    if app_selection != "auto":
        manifest = _fetch_manifest_with_retry(client, app_selection, retries=retries, base_delay=base_delay)
        version_tuple, version_str = manifest_version(manifest)
        return app_selection, version_tuple, version_str, manifest

    results: list[tuple[tuple[int, ...], int, str, str, dict]] = []
    errors: list[str] = []
    for app_id in CHANNELS:
        try:
            manifest = _fetch_manifest_with_retry(client, app_id, retries=retries, base_delay=base_delay)
            version_tuple, version_str = manifest_version(manifest)
            # Prefer MK.RU.PRODUCTION when version numbers tie exactly.
            priority = 1 if app_id == "MK.RU.PRODUCTION" else 0
            results.append((version_tuple, priority, app_id, version_str, manifest))
        except Exception as exc:  # noqa: BLE001 - fallback to remaining channel(s)
            msg = f"{app_id}: {exc}"
            errors.append(msg)
            print(f"Warning: skipping {msg}", file=sys.stderr)

    if not results:
        raise RuntimeError("Unable to retrieve any channel manifest: " + "; ".join(errors))

    version_tuple, _, app_id, version_str, manifest = max(results, key=lambda item: (item[0], item[1]))
    return app_id, version_tuple, version_str, manifest


def build_picker_parts(manifest: dict) -> list[tuple[str, str, int]]:
    """Build (part, url, size) tuples for GamePicker, excluding locale when possible."""
    all_parts = [
        (p["part"], f["url"], int(f.get("size") or 0))
        for p in manifest.get("patches") or []
        for f in p.get("files") or []
        if f.get("name", "").lower().endswith(".dspkg") and f.get("url")
    ]
    non_locale = [row for row in all_parts if row[0].lower() != "locale"]
    selected = non_locale or all_parts
    if not selected:
        raise ValueError(f"No .dspkg archive URLs found in manifest for {manifest.get('app_id')}")
    return selected


def attach_fetch_retries(picker: GamePicker, attempts: int = 4, base_delay: float = 2.0) -> None:
    """Wrap each Remote._fetch on a GamePicker with retry + exponential backoff."""
    for source in picker.sources:
        original_fetch = source._fetch

        def retrying_fetch(
            start: int,
            end: int,
            _orig=original_fetch,
            _attempts=attempts,
            _base_delay=base_delay,
        ) -> None:
            for attempt in range(1, _attempts + 1):
                try:
                    _orig(start, end)
                    return
                except TRANSIENT_ERRORS as exc:
                    if attempt == _attempts:
                        raise
                    delay = _base_delay * (2 ** (attempt - 1))
                    print(
                        f"Warning: HTTP Range {start}-{end - 1} failed "
                        f"(attempt {attempt}/{_attempts}): {exc}; retrying in {delay:.1f}s",
                        file=sys.stderr,
                    )
                    time.sleep(delay)

        source._fetch = retrying_fetch


def open_picker_with_retry(
    parts: list[tuple[str, str, int]],
    *,
    chunk_size: int = 1024 * 1024,
    attempts: int = 3,
    base_delay: float = 2.0,
) -> GamePicker:
    """Construct a GamePicker with retries for transient HTTP/SSL errors."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            picker = GamePicker(parts, chunk_size=chunk_size)
            attach_fetch_retries(picker)
            return picker
        except TRANSIENT_ERRORS as exc:
            last_error = exc
            if attempt == attempts:
                break
            delay = base_delay * (2 ** (attempt - 1))
            print(
                f"Warning: failed to open remote archives "
                f"(attempt {attempt}/{attempts}): {exc}; retrying in {delay:.1f}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise RuntimeError(f"Failed to open remote archives: {last_error}") from last_error


def discover_unbound2_paths(picker: GamePicker) -> list[str]:
    """Find all resource paths under gui/unbound2/ using targeted index filters first."""
    found = {p for p in picker.loose if p.startswith(RESOURCE_PREFIX)}
    for pattern in INDEX_FILTERS:
        for path in picker.list_resources(pattern):
            if path.startswith(RESOURCE_PREFIX):
                found.add(path)
    if not found:
        print(
            "Warning: no gui/unbound2/ entries found in primary indexes; scanning all indexes.",
            file=sys.stderr,
        )
        for path in picker.list_resources("*"):
            if path.startswith(RESOURCE_PREFIX):
                found.add(path)
    if not found:
        raise RuntimeError(f"No resources found under {RESOURCE_PREFIX!r}")
    return sorted(found)


def _local_unbound2_signatures(target_dir: Path) -> dict[str, tuple[int, int]]:
    signatures: dict[str, tuple[int, int]] = {}
    for file_path in target_dir.rglob("*"):
        if not file_path.is_file():
            continue
        rel = f"{RESOURCE_PREFIX}{file_path.relative_to(target_dir).as_posix()}"
        data = file_path.read_bytes()
        signatures[rel] = (len(data), zlib.crc32(data) & 0xFFFFFFFF)
    return signatures


def has_content_diff(repo_root: Path, picker: GamePicker, resource_paths: list[str]) -> bool:
    """Compare remote index (size, crc32) entries with local res/gui/unbound2 files."""
    if (repo_root / LEGACY_SUBPATH).exists():
        return True
    target_dir = repo_root / TARGET_SUBPATH
    if not target_dir.is_dir():
        return True
    if any(p in picker.loose for p in resource_paths):
        return True
    remote_signatures = {
        p: (picker.packed[p].size, picker.packed[p].crc & 0xFFFFFFFF)
        for p in resource_paths
    }
    local_signatures = _local_unbound2_signatures(target_dir)
    return local_signatures != remote_signatures


def validate_resource_path(rel_path: str) -> PurePosixPath:
    """Validate and normalize a resource path under gui/unbound2/."""
    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized:
        raise ValueError(f"Invalid absolute or drive-prefixed resource path: {rel_path!r}")
    pure = PurePosixPath(normalized)
    parts = pure.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe resource path segments: {rel_path!r}")
    if normalized != str(pure) or not normalized.startswith(RESOURCE_PREFIX):
        raise ValueError(f"Resource path must live under {RESOURCE_PREFIX!r}: {rel_path!r}")
    if len(parts) < 3:
        raise ValueError(f"Resource path does not point to a file: {rel_path!r}")
    return pure


def replace_unbound2_files(repo_root: Path, files: dict[str, bytes]) -> None:
    """Stage extracted files, then cleanly replace res/gui/unbound2 and remove legacy unbound2."""
    if not files:
        raise RuntimeError("Refusing to replace repository files with an empty extraction result")

    repo_root = repo_root.resolve()
    validated: list[tuple[PurePosixPath, bytes]] = [
        (validate_resource_path(path), data) for path, data in sorted(files.items())
    ]

    with tempfile.TemporaryDirectory(prefix=".unbound2-staging-", dir=repo_root) as tmp_dir:
        staging_root = Path(tmp_dir)
        for rel_posix, data in validated:
            dest = staging_root.joinpath(*rel_posix.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

        staged_target = staging_root / "gui" / "unbound2"
        if not staged_target.is_dir():
            raise RuntimeError("Staging directory did not contain gui/unbound2")

        target_dir = repo_root / TARGET_SUBPATH
        legacy_dir = repo_root / LEGACY_SUBPATH
        if target_dir.exists():
            shutil.rmtree(target_dir)
        if legacy_dir.exists():
            shutil.rmtree(legacy_dir)

        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged_target), str(target_dir))


def format_commit_message(version: str, app_id: str) -> str:
    """Format a Conventional Commit message for the synced version and channel."""
    label = CHANNEL_LABELS.get(app_id, app_id)
    return f"chore: update unbound2 to {version} ({label})"


def has_git_changes(repo_root: Path) -> bool:
    """Return True if git sees any changes under res/gui/unbound2 or legacy unbound2."""
    if not (repo_root / ".git").exists():
        return False
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--", "res/gui/unbound2", "unbound2"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return bool(proc.stdout.strip())


def write_github_outputs(outputs: dict[str, str]) -> None:
    """Append key=value outputs when running inside GitHub Actions."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            fh.write(f"{key}={value}\n")


def write_github_summary(summary: dict[str, str], *, dry_run: bool, extracted: bool) -> None:
    """Append a concise Markdown summary to GITHUB_STEP_SUMMARY when available."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    mode = "dry-run" if dry_run else ("extracted" if extracted else "skipped (up to date)")
    lines = [
        "### Unbound2 Sync Summary",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Mode | `{mode}` |",
        f"| Channel | `{summary['app_id']}` (`{summary['channel']}`) |",
        f"| Version | `{summary['version']}` |",
        f"| Files | `{summary['file_count']}` |",
        f"| Changed | `{summary['changed']}` |",
        f"| HTTP Requests | `{summary['http_requests']}` |",
        f"| Bytes Downloaded | `{summary['bytes_downloaded']}` |",
        f"| Commit Message | `{summary['commit_message']}` |",
        "",
    ]
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def sync(
    *,
    repo_root: Path,
    app_selection: str = "auto",
    dry_run: bool = False,
    force: bool = False,
    chunk_size_mb: int = 32,
    client: Client | None = None,
    picker_factory=None,
) -> dict[str, str]:
    """Run the full discovery, CRC32 pre-check, extraction, and clean replacement flow."""
    if chunk_size_mb < 1:
        raise ValueError("--chunk-size-mb must be a positive integer")

    repo_root = repo_root.resolve()
    gc_client = client if client is not None else Client(BACKEND)
    app_id, _, version, manifest = select_latest_channel(gc_client, app_selection=app_selection)
    channel_label = CHANNEL_LABELS.get(app_id, app_id)
    commit_message = format_commit_message(version, app_id)

    parts = build_picker_parts(manifest)
    print(f"Selected {app_id} ({channel_label}) version {version} with {len(parts)} archive part(s).")

    if picker_factory is None:
        picker = open_picker_with_retry(parts, chunk_size=1024 * 1024)
    else:
        picker = picker_factory(parts)
        attach_fetch_retries(picker)

    resource_paths = discover_unbound2_paths(picker)
    diff_needed = force or has_content_diff(repo_root, picker, resource_paths)
    print(
        f"Discovered {len(resource_paths)} files under {RESOURCE_PREFIX} "
        f"(build={picker.build}, diff_needed={diff_needed}, "
        f"scan_requests={picker.total_stats['http_requests']}, "
        f"scan_bytes={picker.total_stats['bytes_downloaded']})."
    )

    extracted = False
    changed = diff_needed
    if dry_run:
        print(f"Dry run complete: would commit with message {commit_message!r} (changed={changed}).")
    elif diff_needed:
        extraction_chunk_size = chunk_size_mb * 1024 * 1024
        for source in picker.sources:
            source.chunk_size = extraction_chunk_size
        print(
            f"Extracting {len(resource_paths)} files with "
            f"{chunk_size_mb} MiB HTTP Range chunks..."
        )
        files = picker.extract_files(resource_paths)
        extracted = True
        replace_unbound2_files(repo_root, files)
        if (repo_root / ".git").exists():
            changed = has_git_changes(repo_root)
        else:
            changed = True
        print(f"Replacement complete: {len(files)} files written (changed={changed}).")
    else:
        print("Local res/gui/unbound2 matches remote CRC32/size map; skipping archive download.")
        changed = False

    stats = picker.total_stats
    outputs = {
        "version": version,
        "app_id": app_id,
        "channel": channel_label,
        "commit_message": commit_message,
        "file_count": str(len(resource_paths)),
        "changed": "true" if changed else "false",
        "http_requests": str(stats["http_requests"]),
        "bytes_downloaded": str(stats["bytes_downloaded"]),
    }
    write_github_outputs(outputs)
    write_github_summary(outputs, dry_run=dry_run, extracted=extracted)
    return outputs


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync res/gui/unbound2 files from the latest MK.RU / MK.RPT build."
    )
    parser.add_argument(
        "--app",
        choices=("auto", *CHANNELS),
        default="auto",
        help="Channel to query (default: auto, picks newest between RU and RPT).",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the KorabliUnbound repository root (default: current directory).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check versions and indexes without downloading .pkg data or modifying files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Skip CRC32/size pre-check and force extraction and replacement.",
    )
    parser.add_argument(
        "--chunk-size-mb",
        type=int,
        default=DEFAULT_EXTRACTION_CHUNK_SIZE // (1024 * 1024),
        help="HTTP Range chunk size in MiB during extraction (default: 32).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    sync(
        repo_root=Path(args.repo_root),
        app_selection=args.app,
        dry_run=args.dry_run,
        force=args.force,
        chunk_size_mb=args.chunk_size_mb,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
