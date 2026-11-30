#!/usr/bin/env bash
# Cut a release: bump the version everywhere, test, commit on a release-<version>
# branch, tag, push both and open a pull request (main only takes changes by PR).
#
#   scripts/release.sh 0.2.0 "Short release notes."
#   scripts/release.sh 0.2.0 "Notes" --no-push    # stop after the local tag
#   scripts/release.sh 0.2.0 "Notes" --yes        # do not ask before pushing
#
# Pushing the v<version> tag starts .github/workflows/release.yml, which builds
# the packages and publishes the GitHub release. Merge the pull request to bring
# the version bump onto main.
set -euo pipefail

usage() { sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

version=${1:-}
notes=${2:-}
[[ -n $version && -n $notes ]] || usage
shift 2
push=ask
for arg in "$@"; do
    case $arg in
        --no-push) push=no ;;
        --yes|-y) push=yes ;;
        *) usage ;;
    esac
done

die() { echo "release: $*" >&2; exit 1; }

[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "version must look like 1.2.3, got '$version'"
cd "$(git rev-parse --show-toplevel)"
[[ -z $(git status --porcelain) ]] || die "the working tree has uncommitted changes"
branch=$(git branch --show-current)
[[ $branch == main ]] || echo "release: note, releasing from '$branch', not main" >&2
git rev-parse -q --verify "refs/tags/v$version" >/dev/null && die "tag v$version already exists"
release_branch="release-$version"
git rev-parse -q --verify "refs/heads/$release_branch" >/dev/null && die "branch $release_branch already exists"

current=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')
python3 - "$current" "$version" <<'EOF' || die "version $version is not newer than $current"
import sys
old, new = (tuple(map(int, v.split("."))) for v in sys.argv[1:])
sys.exit(0 if new > old else 1)
EOF

echo "release: $current -> $version"

# Edit the five files that carry the version (tests/test_release.py checks they agree),
# and the README's download links.
python3 - "$version" "$notes" <<'EOF'
import datetime, html, re, sys
version, notes = sys.argv[1], sys.argv[2]
today = datetime.date.today()

def edit(path, pattern, repl, count=1):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    new, n = re.subn(pattern, repl, text, count=count, flags=re.M)
    if n != count:
        sys.exit(f"release: could not update {path} ({pattern!r})")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)
    return text

edit("pyproject.toml", r'^version = "[^"]*"', f'version = "{version}"')
edit("niri_settings/__init__.py", r'^__version__ = "[^"]*"', f'__version__ = "{version}"')

spec = "packaging/niri-settings.spec"
with open(spec, encoding="utf-8") as fh:
    # Reuse the packager name from the newest changelog entry.
    packager = re.search(r"^%changelog\n\* \S+ \S+ \d+ \d+ (.+?) - ", fh.read(), re.M).group(1)
edit(spec, r"^Version:(\s*)\S+", rf"Version:\g<1>{version}")
edit(spec, r"^Release:(\s*)\S+", r"Release:\g<1>1%{?dist}")
stamp = today.strftime("%a %b %d %Y")
bullets = "\n".join(f"- {line.strip()}" for line in notes.splitlines() if line.strip())
edit(spec, r"^%changelog\n", lambda m: f"%changelog\n* {stamp} {packager} - {version}-1\n{bullets}\n\n")

paras = "\n".join(f"        <p>{html.escape(line.strip())}</p>"
                  for line in notes.splitlines() if line.strip())
release = (f'    <release version="{version}" date="{today.isoformat()}">\n'
           f"      <description>\n{paras}\n      </description>\n    </release>\n")
edit("data/io.github.joonaskit.NiriSettings.metainfo.xml", r"^  <releases>\n",
     lambda m: m.group(0) + release)

# The PKGBUILD builds from the v<version> tag, so it needs no checksum
edit("packaging/PKGBUILD", r"^pkgver=\S+", f"pkgver={version}")
edit("packaging/PKGBUILD", r"^pkgrel=\S+", "pkgrel=1")

# The README's install commands download this release's files by name.
with open("README.md", encoding="utf-8") as fh:
    readme = fh.read()
readme, n = re.subn(r"(releases/download/v|niri[-_]settings-)\d+\.\d+\.\d+(?=[/-])", rf"\g<1>{version}", readme)
if not n:
    sys.exit("release: found no release links to update in README.md")
with open("README.md", "w", encoding="utf-8") as fh:
    fh.write(readme)
EOF

echo "release: running the tests"
if ! QT_QPA_PLATFORM=offscreen python3 -m unittest discover -s tests -t . ; then
    echo "release: tests failed; the version edits are left in the tree (git checkout . to undo)" >&2
    exit 1
fi

git switch -q -c "$release_branch"
git add pyproject.toml niri_settings/__init__.py packaging/niri-settings.spec \
    packaging/PKGBUILD data/io.github.joonaskit.NiriSettings.metainfo.xml README.md
git commit -q -m "Release $version" -m "$notes"
git tag -a "v$version" -m "niri settings $version" -m "$notes"
echo "release: committed on $release_branch and tagged v$version"

open_pr() {
    gh pr create --base "$branch" --head "$release_branch" --title "Release $version" \
        --body "Version bump for v$version. The tag is pushed, so the Release workflow is already building it; merge this to bring the bump onto $branch.

$notes"
}

if [[ $push == ask ]]; then
    read -r -p "Push $release_branch and v$version to origin and open a pull request into $branch? [y/N] " answer
    [[ $answer == [yY]* ]] && push=yes || push=no
fi
if [[ $push == yes ]]; then
    git push -u origin "$release_branch" "v$version"
    echo "release: pushed; the Release workflow builds and publishes it"
    if ! command -v gh >/dev/null || ! open_pr; then
        echo "release: open a pull request from $release_branch into $branch to finish" >&2
    fi
else
    echo "release: not pushed. When ready: git push -u origin $release_branch v$version," \
        "then open a pull request from $release_branch into $branch"
fi
git switch -q "$branch"
