#!/usr/bin/env python3
"""Dry-run CLI to inspect entities extracted from captured HTML files or batches (no DB writes)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any

from kass_contracts import RawCapture
from kass_ingestor.normalizers import LinkedInNormalizer, NormalizedBundle


_FRAME_SIDECAR_RE = re.compile(r"_frame-[^/\\]+\.html$", re.IGNORECASE)


def _load_sidecar_frames(html_path: Path, explicit_manifest: Path | None) -> list[dict[str, Any]]:
    manifest_path = explicit_manifest
    if manifest_path is None:
        candidate = html_path.with_suffix(".frames.json")
        if candidate.is_file():
            manifest_path = candidate

    if manifest_path is None or not manifest_path.is_file():
        return []

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    frames: list[dict[str, Any]] = []
    for entry in manifest.get("frames") or []:
        if not isinstance(entry, dict) or not entry.get("filename"):
            continue
        frame_file = manifest_path.parent / str(entry["filename"])
        if not frame_file.is_file():
            continue
        frames.append(
            {
                "frameId": entry.get("frameId"),
                "parentFrameId": entry.get("parentFrameId", 0),
                "url": entry.get("url", ""),
                "title": entry.get("title", ""),
                "html": frame_file.read_text(encoding="utf-8", errors="replace"),
            }
        )
    return frames


def _load_capture_metadata(html_path: Path) -> dict[str, Any] | None:
    candidate = html_path.with_suffix(".capture.json")
    if not candidate.is_file():
        return None
    try:
        parsed = json.loads(candidate.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def inspect_capture_file(
    html_path: Path,
    *,
    platform: str = "linkedin",
    frames_manifest: Path | None = None,
) -> NormalizedBundle:
    if platform != "linkedin":
        raise ValueError(f"Unsupported platform '{platform}'. Currently supported: linkedin")

    html = html_path.read_text(encoding="utf-8", errors="replace")
    frames = _load_sidecar_frames(html_path, frames_manifest)
    capture_meta = _load_capture_metadata(html_path)

    payload: dict[str, Any] = {
        "html": html,
        "frames": frames,
    }
    if capture_meta and isinstance(capture_meta.get("conversation"), dict):
        payload["conversation"] = capture_meta["conversation"]

    capture = RawCapture(
        capture_id=f"cli-dry-run:{html_path.name}",
        platform_id=platform,
        platform_connection_id="cli-dry-run",
        resource_type=(
            str(capture_meta["resourceType"])
            if capture_meta and capture_meta.get("resourceType")
            else "html_document"
        ),
        payload_format="captured-html",
        payload_version="1.0",
        payload=payload,
    )
    return LinkedInNormalizer().normalize(capture)


def discover_batch_html_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if target.is_dir():
        files = [
            p
            for p in sorted(target.glob("*.html"))
            if not _FRAME_SIDECAR_RE.search(p.name)
        ]
        return files
    return []


def inspect_capture_batch(
    target: Path,
    *,
    platform: str = "linkedin",
    frames_manifest: Path | None = None,
) -> list[tuple[Path, NormalizedBundle]]:
    files = discover_batch_html_files(target)
    if not files:
        raise FileNotFoundError(f"No capture .html files found at: {target}")
    results: list[tuple[Path, NormalizedBundle]] = []
    for html_file in files:
        manifest = frames_manifest if len(files) == 1 else None
        results.append(
            (
                html_file,
                inspect_capture_file(html_file, platform=platform, frames_manifest=manifest),
            )
        )
    return results


def _format_summary(bundle: NormalizedBundle, html_path: Path) -> str:
    msg_count = sum(len(c.messages) for c in bundle.conversations)
    lines = [
        f"File          : {html_path}",
        f"Platform      : {bundle.platform.platform_id} (appId={bundle.platform.app_id}, service={bundle.platform.service_name}, urn={bundle.platform.application_urn})",
        f"Connections   : {len(bundle.connections)}",
        f"Identities    : {len(bundle.identities)}",
        f"People        : {len(bundle.people)}",
        f"Conversations : {len(bundle.conversations)}",
        f"Messages      : {msg_count}",
        f"Mentions      : {len(bundle.mentions)}",
        f"Notifications : {len(bundle.notifications)}",
    ]
    if bundle.warnings:
        lines.append("Warnings:")
        for w in bundle.warnings:
            lines.append(f"  - {w}")
    lines.append("")
    lines.append(json.dumps(bundle.to_dict(), indent=2, ensure_ascii=False))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect entities extracted from captured HTML files or a batch directory without writing to a database."
    )
    parser.add_argument(
        "target",
        type=Path,
        help="Path to a captured .html file or a batch directory containing .html captures",
    )
    parser.add_argument(
        "--platform",
        default="linkedin",
        help="Source platform normalizer to run (default: linkedin)",
    )
    parser.add_argument(
        "--frames-manifest",
        type=Path,
        default=None,
        help="Optional path to .frames.json sidecar manifest (auto-detected if sibling exists)",
    )
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="summary",
        help="Output format (default: summary)",
    )
    args = parser.parse_args(argv)

    if not args.target.exists():
        print(f"Error: Path not found: {args.target}", file=sys.stderr)
        return 1

    try:
        batch_results = inspect_capture_batch(
            args.target,
            platform=args.platform,
            frames_manifest=args.frames_manifest,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.format == "json":
        if len(batch_results) == 1 and args.target.is_file():
            print(json.dumps(batch_results[0][1].to_dict(), indent=2, ensure_ascii=False))
        else:
            print(
                json.dumps(
                    {
                        "batchTarget": str(args.target),
                        "fileCount": len(batch_results),
                        "captures": [
                            {"file": str(p), "bundle": b.to_dict()}
                            for p, b in batch_results
                        ],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
    else:
        for idx, (file_path, bundle) in enumerate(batch_results):
            if idx > 0:
                print("\n" + ("=" * 72) + "\n")
            print(_format_summary(bundle, file_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
