#!/usr/bin/env python3
"""Sync ClusterImageSets from Quay.io OCP release tags.

Queries the Quay.io tag API for openshift-release-dev/ocp-release,
discovers new versions matching tracked prefixes, and generates
ClusterImageSet YAML files for any versions not already present.

Discovery mechanism borrowed from:
  stolostron/acm-hive-openshift-releases/tooling/create-ocp-clusterimagesets.py
"""

import json
import os
import re
import sys
from collections import defaultdict

import requests

QUAY_API = "https://quay.io/api/v1/repository/openshift-release-dev/ocp-release/tag"
IMAGESET_DIR = "cluster-artifacts/global/clusterimagesets"
CONFIG_FILE = "tracked-ocp-versions.json"

CLUSTERIMAGESET_TEMPLATE = """\
apiVersion: hive.openshift.io/v1
kind: ClusterImageSet
metadata:
  name: {name}
spec:
  releaseImage: quay.io/openshift-release-dev/ocp-release:{tag}
"""


def load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def get_existing_imagesets():
    """Return set of existing ClusterImageSet filenames (without .yaml)."""
    if not os.path.isdir(IMAGESET_DIR):
        os.makedirs(IMAGESET_DIR, exist_ok=True)
        return set()
    return {
        f.replace(".yaml", "")
        for f in os.listdir(IMAGESET_DIR)
        if f.endswith(".yaml")
    }


def fetch_matching_tags(versions, arch):
    """Query Quay.io tag API and return tags matching tracked versions."""
    matching = []
    page = 1
    while True:
        resp = requests.get(QUAY_API, params={"page": page}, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        for tag_info in data.get("tags", []):
            tag = tag_info.get("name", "")
            for version in versions:
                if (tag.startswith(version + ".") and tag.endswith(arch)
                        and "multi" not in tag):
                    matching.append(tag)
                    break

        if not data.get("has_additional", False):
            break
        page += 1

    return matching


def tag_to_name(tag, arch):
    """Convert a Quay tag to a ClusterImageSet name.

    '5.0.4-x86_64'       -> 'img5.0.4-x86-64'
    '5.1.0-ec.3-x86_64'  -> 'img5.1.0-ec.3-x86-64'
    """
    version = tag[: -(len(arch) + 1)]  # strip "-x86_64"
    arch_clean = arch.replace("_", "-")  # "x86_64" -> "x86-64"
    return f"img{version}-{arch_clean}"


def cleanup_superseded_prerelease(all_tags, arch, pinned=None, dry_run=False):
    """Remove EC/RC ClusterImageSet files superseded by a GA release.

    A GA tag is one whose version part (tag minus arch suffix) does NOT
    contain '-ec.' or '-rc.'.  For each GA version found (e.g. '5.0.5'),
    any existing file matching img{ga_version}-ec.* or img{ga_version}-rc.*
    is deleted.

    Pinned versions are never deleted.

    Returns a sorted list of removed EC/RC version strings.
    """
    if pinned is None:
        pinned = []

    # Collect GA versions from the full tag list
    ga_versions = set()
    for tag in all_tags:
        version = tag[: -(len(arch) + 1)]  # strip "-x86_64"
        if "-ec." not in version and "-rc." not in version:
            ga_versions.add(version)

    if not ga_versions:
        return []

    removed_versions = []
    for fname in sorted(os.listdir(IMAGESET_DIR)):
        if not fname.endswith(".yaml"):
            continue
        for ga_ver in ga_versions:
            prefix_ec = f"img{ga_ver}-ec."
            prefix_rc = f"img{ga_ver}-rc."
            if fname.startswith(prefix_ec) or fname.startswith(prefix_rc):
                filepath = os.path.join(IMAGESET_DIR, fname)
                # Extract the EC/RC version from the filename
                # e.g. img5.0.5-ec.1-x86-64.yaml -> 5.0.5-ec.1
                name_no_ext = fname.replace(".yaml", "")
                # Strip "img" prefix and architecture suffix ("-x86-64")
                arch_clean = arch.replace("_", "-")
                suffix = f"-{arch_clean}"
                if name_no_ext.endswith(suffix):
                    ver = name_no_ext[3 : -len(suffix)]  # strip "img" and "-x86-64"
                else:
                    ver = name_no_ext[3:]  # just strip "img"
                # Skip pinned versions
                if ver in pinned:
                    print(f"  Preserved (pinned): {filepath}")
                    break
                removed_versions.append(ver)
                if dry_run:
                    print(f"  Would remove (superseded by {ga_ver} GA): {filepath}")
                else:
                    os.remove(filepath)
                    print(f"  Removed (superseded by {ga_ver} GA): {filepath}")
                break

    return sorted(set(removed_versions))


def version_sort_key(version_str):
    """Parse a version string like '4.17.61' into a tuple of ints for numeric sort."""
    parts = []
    for part in re.split(r'[.\-]', version_str):
        try:
            parts.append((0, int(part)))
        except ValueError:
            parts.append((1, part))
    return tuple(parts)


def enforce_max_patches(max_patches, arch, pinned=None, dry_run=False):
    """Enforce a maximum number of GA patch releases per minor version.

    Groups all existing GA ClusterImageSet files by minor version,
    sorts numerically, and removes the oldest if there are more than
    max_patches per minor version.

    Pinned versions are never deleted, even if they exceed the limit.
    EC/RC files are NOT counted or affected.

    Returns a sorted list of removed GA version strings.
    """
    if not max_patches or not os.path.isdir(IMAGESET_DIR):
        return []

    if pinned is None:
        pinned = []

    arch_clean = arch.replace("_", "-")
    suffix = f"-{arch_clean}.yaml"

    # Collect GA files grouped by minor version
    ga_by_minor = defaultdict(list)

    for fname in os.listdir(IMAGESET_DIR):
        if not fname.endswith(".yaml") or not fname.startswith("img"):
            continue
        name_no_ext = fname.replace(".yaml", "")
        # Strip "img" prefix and architecture suffix
        if name_no_ext.endswith(f"-{arch_clean}"):
            ver = name_no_ext[3: -len(f"-{arch_clean}")]
        else:
            continue  # skip files without expected arch suffix

        # Skip EC/RC versions
        if "-ec." in ver or "-rc." in ver:
            continue

        # Determine minor version (e.g., "4.17" from "4.17.61")
        ver_parts = ver.split(".")
        if len(ver_parts) >= 2:
            minor = f"{ver_parts[0]}.{ver_parts[1]}"
        else:
            continue  # unexpected format

        ga_by_minor[minor].append((ver, fname))

    removed_versions = []

    for minor, files in sorted(ga_by_minor.items()):
        # Sort by version number numerically
        files.sort(key=lambda x: version_sort_key(x[0]))

        if len(files) > max_patches:
            to_remove = files[: len(files) - max_patches]
            for ver, fname in to_remove:
                # Skip pinned versions
                if ver in pinned:
                    print(f"  Preserved (pinned, max_patches={max_patches} for {minor}): "
                          f"{os.path.join(IMAGESET_DIR, fname)}")
                    continue
                filepath = os.path.join(IMAGESET_DIR, fname)
                if dry_run:
                    print(f"  Would remove (max_patches={max_patches} for {minor}): {filepath}")
                else:
                    os.remove(filepath)
                    print(f"  Removed (max_patches={max_patches} for {minor}): {filepath}")
                removed_versions.append(ver)

    return sorted(set(removed_versions))


def truncate_versions_for_title(versions_str, max_len=220, all_versions=None):
    """Truncate versions string to fit within PR title length limit.

    The PR title prefix "Auto-sync OCP ClusterImageSets: " is 36 chars,
    so versions_str should be at most ~220 chars.

    If truncation is needed, cuts to fit and appends " (+N more)".
    """
    if len(versions_str) <= max_len:
        return versions_str

    if all_versions is None:
        all_versions = [v.strip() for v in versions_str.split(",")]

    total = len(all_versions)
    result_parts = []
    included = 0
    for v in all_versions:
        remaining = total - included
        # Calculate what the suffix would be
        suffix = f" (+{remaining - (included + 1)} more)" if remaining > 1 else ""
        candidate = ", ".join(result_parts + [v])
        # Check if adding the next version plus a potential suffix fits
        if len(candidate + suffix) > max_len and included > 0:
            break
        result_parts.append(v)
        included += 1

    omitted = total - included
    if omitted > 0:
        return ", ".join(result_parts) + f" (+{omitted} more)"
    return ", ".join(result_parts)


def main():
    config = load_config()
    versions = config["tracked_versions"]
    arch = config.get("architecture", "x86_64")
    pinned = config.get("pinned", [])
    dry_run = os.environ.get("DRY_RUN", "").lower() in ("true", "1", "yes")

    if dry_run:
        print("=" * 60)
        print("DRY RUN — no changes will be made")
        print("=" * 60)

    print(f"Tracking OCP versions: {versions}")
    print(f"Architecture: {arch}")
    if pinned:
        print(f"Pinned versions: {pinned}")

    existing = get_existing_imagesets()
    print(f"Found {len(existing)} existing ClusterImageSet(s)")

    print("Querying Quay.io for OCP release tags...")
    tags = fetch_matching_tags(versions, arch)
    print(f"Found {len(tags)} matching tag(s) on Quay.io")

    new_count = 0
    new_versions = []
    for tag in sorted(tags):
        name = tag_to_name(tag, arch)
        if name not in existing:
            filepath = os.path.join(IMAGESET_DIR, f"{name}.yaml")
            if dry_run:
                print(f"  Would create: {filepath}")
            else:
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(CLUSTERIMAGESET_TEMPLATE.format(name=name, tag=tag))
                print(f"  Created: {filepath}")
            # Extract version string by stripping the architecture suffix
            version = tag[: -(len(arch) + 1)]
            new_versions.append(version)
            new_count += 1

    new_versions_sorted = sorted(set(new_versions))
    versions_str = ", ".join(new_versions_sorted)
    print(f"\nNew ClusterImageSets {'that would be ' if dry_run else ''}created: {new_count}")
    if new_versions_sorted:
        print(f"New versions: {versions_str}")

    # Clean up EC/RC files superseded by GA releases
    print("\nChecking for superseded EC/RC ClusterImageSets...")
    removed = cleanup_superseded_prerelease(tags, arch, pinned=pinned, dry_run=dry_run)
    if removed:
        print(f"{'Would remove' if dry_run else 'Removed'} {len(removed)} superseded EC/RC "
              f"version(s): {', '.join(removed)}")
    else:
        print("No superseded EC/RC ClusterImageSets to remove")

    # Enforce max_patches_per_version limit on GA releases
    max_patches = config.get("max_patches_per_version")
    max_patches_removed = []
    if max_patches:
        print(f"\nEnforcing max_patches_per_version={max_patches}...")
        max_patches_removed = enforce_max_patches(max_patches, arch, pinned=pinned,
                                                  dry_run=dry_run)
        if max_patches_removed:
            print(f"{'Would remove' if dry_run else 'Removed'} {len(max_patches_removed)} "
                  f"old GA patch version(s): {', '.join(max_patches_removed)}")
        else:
            print("No GA patch versions exceeded the limit")

    # Combine all removals
    all_removed = sorted(set(removed + max_patches_removed))
    removed_str = ", ".join(all_removed)
    removed_count = len(all_removed)

    if dry_run:
        print("\n" + "=" * 60)
        print("DRY RUN — no changes made")
        print("=" * 60)

    # Truncate versions string for PR title (max ~220 chars to stay under
    # GitHub's 256-char title limit with the prefix)
    title_versions_str = truncate_versions_for_title(
        versions_str, max_len=220, all_versions=new_versions_sorted
    )

    # Write to GITHUB_OUTPUT if running in GitHub Actions
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as f:
            f.write(f"new_versions={title_versions_str}\n")
            f.write(f"new_count={new_count}\n")
            f.write(f"removed_versions={removed_str}\n")
            f.write(f"removed_count={removed_count}\n")

    return new_count


if __name__ == "__main__":
    main()
