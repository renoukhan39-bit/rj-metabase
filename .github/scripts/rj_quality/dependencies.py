"""Check new resolved package versions against GitHub's reviewed advisory database."""

import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib


def coordinates(path, text):
    if not text:
        return set()
    name = Path(path).name
    if name == "bun.lock":
        # Bun uses JSON with trailing commas. Only strip commas outside strings.
        normalized = re.sub(r'"(?:[^"\\]|\\.)*"|,(?=\s*[\]}])', lambda m: "" if m[0] == "," else m[0], text)
        packages = json.loads(normalized)["packages"]
        return {("npm", spec[0]) for spec in packages.values() if "@workspace:" not in spec[0]}
    if name == "package-lock.json":
        return {
            ("npm", entry.get("name", key.split("node_modules/")[-1]) + "@" + entry["version"])
            for key, entry in json.loads(text)["packages"].items()
            if key and not entry.get("link")
        }
    if name == "uv.lock":
        return {
            ("pip", entry["name"] + "@" + entry["version"])
            for entry in tomllib.loads(text)["package"]
            if "registry" in entry["source"]
        }
    if name == "deps.edn":
        # Literal Maven coordinates used by tools.deps. Ignore commented entries.
        source = re.sub(r";[^\n]*", "", text)
        return {
            ("maven", group + ":" + artifact + "@" + version)
            for group, artifact, version in re.findall(
                r'([\w.-]+)/([\w.-]+)\s*\{\s*:mvn/version\s+"([^"]+)"', source
            )
        }
    if name == "pyproject.toml":
        py = tomllib.loads(text)
        lines = py.get("build-system", {}).get("requires", []) + py["project"].get("dependencies", [])
        for group in py["project"].get("optional-dependencies", {}).values():
            lines.extend(group)
    elif name.startswith("requirements") and name.endswith(".txt"):
        lines = text.splitlines()
    else:
        return set()
    pins = set()
    for line in lines:
        req = line.partition("#")[0].strip()
        if req:
            pin = re.fullmatch(r"([\w.-]+)(?:\[[\w,.-]+\])?==([\w.+-]+)", req)
            if not pin:
                raise ValueError(f"Use exact Python pins in {path}")
            pins.add(("pip", pin[1] + "@" + pin[2]))
    return pins


def changed(path, old, new, files):
    if Path(path).name == "package.json":
        before, after = json.loads(old or "{}"), json.loads(new)
        if any(
            before.get(k) != after.get(k)
            for k in (
                "dependencies",
                "devDependencies",
                "optionalDependencies",
                "peerDependencies",
                "overrides",
                "resolutions",
            )
        ):
            lock = str(Path(path).with_name("package-lock.json"))
            if not {lock, "bun.lock"} & files:
                raise ValueError(f"Update a resolved lockfile for {path}")
    if Path(path).name == "deps.edn":
        # A changed version using a new layout must never silently leave the scan.
        if old.count(":mvn/version") < new.count(":mvn/version") and not coordinates(
            path, new
        ) - coordinates(path, old):
            raise ValueError("Unrecognized Maven coordinate")
    return coordinates(path, new) - coordinates(path, old)


def scan(packages):
    for ecosystem in sorted({eco for eco, _ in packages}):
        specs = sorted({name for eco, name in packages if eco == ecosystem})
        for start in range(0, len(specs), 25):
            group = specs[start : start + 25]
            if any(not re.fullmatch(r"@?[\w./:-]+@[\w.+-]+", name) for name in group):
                raise ValueError("Unsupported dependency coordinate. Add a resolver before adoption.")
            result = json.loads(
                subprocess.check_output(
                    [
                        "gh",
                        "api",
                        "--method",
                        "GET",
                        "/advisories",
                        "-f",
                        "type=reviewed",
                        "-f",
                        "ecosystem=" + ecosystem,
                        "-f",
                        "affects=" + ",".join(group),
                    ]
                )
            )
            if not isinstance(result, list):
                raise ValueError("Advisory service returned an invalid response")
            if result:
                ids = ", ".join(item["ghsa_id"] for item in result)
                raise ValueError(f"Vulnerable {ecosystem} dependency in {group}: {ids}")
    print(f"Checked {len(packages)} introduced package versions")


def main(base):
    paths = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "--diff-filter=ACMT", "-z", base, "HEAD", "--"],
        text=True,
    )
    files = set(paths.split("\0")) - {""}
    packages = set()
    for path in files:
        if Path(path).name not in {
            "bun.lock",
            "package.json",
            "package-lock.json",
            "pyproject.toml",
            "deps.edn",
            "uv.lock",
        } and not Path(path).match("requirements*.txt"):
            continue
        previous = subprocess.run(["git", "show", f"{base}:{path}"], text=True, capture_output=True)
        current = subprocess.check_output(["git", "show", f"HEAD:{path}"], text=True)
        packages.update(changed(path, previous.stdout, current, files))
    scan(packages)


if __name__ == "__main__":
    main(sys.argv[1])
