"""Moves im28-sparkyfitness to the newest SparkyFitness release: image tags, digests and version.

Prints "current=", "latest=" and "changed=" lines for GITHUB_OUTPUT. Reads only GitHub's and Docker Hub's
public APIs. Postgres is left alone, because a new major version needs a manual data migration.
"""
import json
import os
import pathlib
import re
import urllib.request

APP = pathlib.Path(__file__).resolve().parents[2] / "im28-sparkyfitness"
IMAGES = ("codewithcj/sparkyfitness_server", "codewithcj/sparkyfitness")


def get(url):
    headers = {"Accept": "application/json"}
    if "api.github.com" in url and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        return json.load(r)


def main():
    compose_path, manifest_path = APP / "docker-compose.yml", APP / "umbrel-app.yml"
    compose, manifest = compose_path.read_text(), manifest_path.read_text()
    current = re.search(r'^version: "([^"]+)"', manifest, re.M).group(1)
    tag = get("https://api.github.com/repos/CodeWithCJ/SparkyFitness/releases/latest")["tag_name"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise SystemExit(f"unexpected release tag: {tag!r}")
    latest = tag[1:]
    # A package-only revision looks like 1.13.2-1; compare the upstream part.
    newer = tuple(map(int, latest.split("."))) > tuple(map(int, current.split("-")[0].split(".")))
    if newer:
        for image in IMAGES:
            digest = get(f"https://hub.docker.com/v2/repositories/{image}/tags/{tag}")["digest"]
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise SystemExit(f"unexpected digest for {image}: {digest!r}")
            compose, n = re.subn(rf"(image: ){re.escape(image)}:\S+", rf"\g<1>{image}:{tag}@{digest}", compose)
            if n != 1:
                raise SystemExit(f"expected one {image} line, found {n}")
        manifest = re.sub(r'^version: ".*"', f'version: "{latest}"', manifest, count=1, flags=re.M)
        notes = f"SparkyFitness {latest}: https://github.com/CodeWithCJ/SparkyFitness/releases/tag/{tag}"
        manifest = re.sub(r'^releaseNotes: ".*"', f'releaseNotes: "{notes}"', manifest, count=1, flags=re.M)
        compose_path.write_text(compose)
        manifest_path.write_text(manifest)
    print(f"current={current}\nlatest={latest}\nchanged={'true' if newer else 'false'}")


if __name__ == "__main__":
    main()
