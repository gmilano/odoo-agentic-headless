#!/usr/bin/env python3
"""
Export OKF bundle from Odoo Agentic Headless to disk.

Usage:
    python3 scripts/export-okf.py [--url http://localhost:8069] [--key TOKEN] [--commit]

Env vars:
    AGENTIC_URL      base URL for Odoo (default: http://localhost:8069)
    AGENTIC_API_KEY  bearer token (default: agent-secret-change-me)
"""

import argparse, json, os, subprocess, sys, urllib.request, urllib.error
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
OUT_ROOT = REPO_ROOT / "okf-export"


def fetch_bundle(base_url, api_key):
    url = f"{base_url.rstrip('/')}/agentic/v1/okf_bundle"
    body = json.dumps({"sample_limit": 3}).encode()
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def write_bundle(bundle, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for f in bundle.get("files", []):
        path = out_dir / f["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f["content"], encoding="utf-8")
        written.append(f["path"])
    # Write bundle manifest for the graph viewer
    manifest = {
        "bundle_name": bundle.get("bundle_name", "odoo-agentic-headless"),
        "generated_at": bundle.get("generated_at", ""),
        "files": [{"path": f["path"], "content_type": f.get("content_type", "text/markdown")} for f in bundle.get("files", [])],
    }
    (out_dir / "bundle.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return written


def update_latest(out_dir):
    """Overwrite latest/ with the contents of out_dir."""
    latest = OUT_ROOT / "latest"
    latest.mkdir(parents=True, exist_ok=True)
    # Clear old files
    import shutil
    for item in latest.iterdir():
        if item.name == "viewer":
            continue  # preserve viewer
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    # Copy from out_dir
    shutil.copytree(str(out_dir), str(latest), dirs_exist_ok=True)


def git_commit(stamp):
    try:
        subprocess.run(
            ["git", "-C", str(REPO_ROOT), "add", "okf-export/latest/"],
            check=True, capture_output=True,
        )
        msg = f"okf: materialize OKF bundle snapshot {stamp}"
        subprocess.run(
            ["git", "-C", str(REPO_ROOT), "commit", "-m", msg],
            check=True, capture_output=True,
        )
        print(f"[export-okf] committed: {msg}")
    except subprocess.CalledProcessError as e:
        print(f"[export-okf] git commit skipped: {e.stderr.decode().strip()}")


def main():
    parser = argparse.ArgumentParser(description="Export OKF bundle to disk")
    parser.add_argument("--url", default=os.getenv("AGENTIC_URL", "http://localhost:8069"))
    parser.add_argument("--key", default=os.getenv("AGENTIC_API_KEY", "agent-secret-change-me"))
    parser.add_argument("--commit", action="store_true", help="git commit after export")
    args = parser.parse_args()

    print(f"[export-okf] fetching bundle from {args.url} ...")
    try:
        data = fetch_bundle(args.url, args.key)
    except urllib.error.URLError as e:
        print(f"[export-okf] ERROR: cannot reach Odoo at {args.url}: {e}")
        sys.exit(1)

    if data.get("status") != "ok":
        print(f"[export-okf] ERROR: API returned status={data.get('status')}")
        print(json.dumps(data, indent=2))
        sys.exit(1)

    bundle = data["okf_bundle"]
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")
    out_dir = OUT_ROOT / stamp

    written = write_bundle(bundle, out_dir)
    print(f"[export-okf] wrote {len(written)} files → okf-export/{stamp}/")

    update_latest(out_dir)
    print(f"[export-okf] updated okf-export/latest/")

    viewer_url = f"file://{REPO_ROOT}/okf-export/viewer/index.html"
    print(f"[export-okf] viewer: {viewer_url}")

    if args.commit:
        git_commit(stamp)
    else:
        print("[export-okf] tip: pass --commit to git-commit the snapshot")


if __name__ == "__main__":
    main()
