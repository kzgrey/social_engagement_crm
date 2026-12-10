#!/usr/bin/env python3
"""Dry-run CLI to inspect entities extracted by a normalizer from a captured HTML file (no DB writes)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from kass_contracts import RawCapture
from kass_ingestor.normalizers import LinkedInNormalizer, NormalizedBundle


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

    capture = RawCapture(
        capture_id=f"cli-dry-run:{html_path.name}",
        platform_id=platform,
        platform_connection_id="cli-dry-run",
        resource_type="html_document",
        payload_format="captured-html",
        payload_version="1.0",
        payload={
            "html": html,
            "frames": frames,
        },
    )
    return LinkedInNormalizer().normalize(capture)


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
        description="Inspect entities extracted from a captured HTML file without writing to a database."
    )
    parser.add_argument("html_file", type=Path, help="Path to the captured .html file")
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

    if not args.html_file.is_file():
        print(f"Error: File not found: {args.html_file}", file=sys.stderr)
        return 1

    bundle = inspect_capture_file(
        args.html_file,
        platform=args.platform,
        frames_manifest=args.frames_manifest,
    )

    if args.format == "json":
        print(json.dumps(bundle.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(_format_summary(bundle, args.html_file))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
