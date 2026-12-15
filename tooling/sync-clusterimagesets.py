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
import sys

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
                if tag.startswith(version + ".") and tag.endswith(arch):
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


def cleanup_superseded_prerelease(all_tags, arch):
    """Remove EC/RC ClusterImageSet files superseded by a GA release.

    A GA tag is one whose version part (tag minus arch suffix) does NOT
    contain '-ec.' or '-rc.'.  For each GA version found (e.g. '5.0.5'),
    any existing file matching img{ga_version}-ec.* or img{ga_version}-rc.*
    is deleted.

    Returns a sorted list of removed EC/RC version strings.
    """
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
                removed_versions.append(ver)
                os.remove(filepath)
                print(f"  Removed (superseded by {ga_ver} GA): {filepath}")
                break

    return sorted(set(removed_versions))


def main():
    config = load_config()
    versions = config["tracked_versions"]
    arch = config.get("architecture", "x86_64")

    print(f"Tracking OCP versions: {versions}")
    print(f"Architecture: {arch}")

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
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(CLUSTERIMAGESET_TEMPLATE.format(name=name, tag=tag))
            print(f"  Created: {filepath}")
            # Extract version string by stripping the architecture suffix
            version = tag[: -(len(arch) + 1)]
            new_versions.append(version)
            new_count += 1

    new_versions_sorted = sorted(set(new_versions))
    versions_str = ", ".join(new_versions_sorted)
    print(f"\nNew ClusterImageSets created: {new_count}")
    if new_versions_sorted:
        print(f"New versions: {versions_str}")

    # Clean up EC/RC files superseded by GA releases
    print("\nChecking for superseded EC/RC ClusterImageSets...")
    removed = cleanup_superseded_prerelease(tags, arch)
    removed_str = ", ".join(removed)
    removed_count = len(removed)
    if removed:
        print(f"Removed {removed_count} superseded EC/RC version(s): {removed_str}")
    else:
        print("No superseded EC/RC ClusterImageSets to remove")

    # Write to GITHUB_OUTPUT if running in GitHub Actions
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as f:
            f.write(f"new_versions={versions_str}\n")
            f.write(f"new_count={new_count}\n")
            f.write(f"removed_versions={removed_str}\n")
            f.write(f"removed_count={removed_count}\n")

    return new_count


if __name__ == "__main__":
    main()
