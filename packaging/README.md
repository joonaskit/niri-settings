# Packaging and releases

The app id is `io.github.joonaskit.NiriSettings`. It names the desktop entry, the icon,
the AppStream file and the Wayland app-id the window gets (for niri window rules).

## Build the RPM locally

Needs `rpm-build`, `git`, `python3-setuptools` and the build dependencies
(`dnf builddep packaging/niri-settings.spec`).

```
make -f .copr/Makefile srpm            # source RPM of HEAD into dist/
rpmbuild --rebuild dist/niri-settings-*.src.rpm
sudo dnf install ~/rpmbuild/RPMS/noarch/niri-settings-*.noarch.rpm
```

Without those tools on the host, build in a container:

```
podman run --rm -v "$PWD":/src:Z -w /src registry.fedoraproject.org/fedora:44 bash -c '
  dnf -y install git rpm-build make python3-devel python3-setuptools pyproject-rpm-macros "dnf-command(builddep)" &&
  make -f .copr/Makefile srpm &&
  dnf -y builddep dist/*.src.rpm &&
  { rpmbuild -rr dist/*.src.rpm --define "_srcrpmdir /tmp/br" || true; } &&
  dnf -y builddep /tmp/br/*.buildreqs.nosrc.rpm &&
  rpmbuild --rebuild dist/*.src.rpm --define "_rpmdir /src/dist"'
```

`%check` runs the whole test suite with `niri validate`, so a build that passes has
checked every schema default against the packaged niri.

## Build the Arch package locally

`PKGBUILD` builds the tag `v$pkgver` from GitHub, so it needs no checksum and builds as
soon as the tag is pushed. From this folder:

```
makepkg -si        # builds, runs check() (the test suite and both data validators), installs
```

Without Arch on the host, build in a container (makepkg will not run as root):

```
podman run --rm -v "$PWD":/src:Z -w /src/packaging archlinux:base-devel bash -c '
  pacman -Syu --noconfirm git && useradd -m builder &&
  echo "builder ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/builder &&
  chown -R builder . && sudo -u builder makepkg --syncdeps --noconfirm'
```

To test unreleased changes, point `source` at your checkout for that build:
`source=("$pkgname::git+file://$PWD/..#branch=main")`.

### AUR

The AUR package is its own git repo holding the PKGBUILD and a generated `.SRCINFO`.
The PKGBUILD builds from the tag, so publish it once the release tag is pushed:

```
git clone ssh://aur@aur.archlinux.org/niri-settings.git aur-niri-settings
cp packaging/PKGBUILD aur-niri-settings/
cd aur-niri-settings
makepkg --printsrcinfo > .SRCINFO
git add PKGBUILD .SRCINFO && git commit -m "Update to <version>" && git push
```

Users then install with an AUR helper, e.g. `paru -S niri-settings`.

## COPR

Create a project at copr.fedorainfracloud.org, add a package with source type **SCM**:

- Clone URL: `https://github.com/joonaskit/niri-settings`
- Spec file: `packaging/niri-settings.spec`
- SRPM build method: `make srpm` (uses `.copr/Makefile`)

Turn on the GitHub webhook in the project's Integrations to rebuild on every push, or build
only tags. Users then install with `dnf copr enable <owner>/niri-settings` and
`dnf install niri-settings`.

## Releasing a version

```
scripts/release.sh 0.2.0 "One line per change.
Another change."
```

From a clean `main`, the script:

1. checks the version is newer than the current one and the tag does not exist yet;
2. writes it to `pyproject.toml`, `niri_settings/__init__.py`, the spec (`Version`,
   `Release: 1`, a `%changelog` entry) and the PKGBUILD (`pkgver`, `pkgrel=1`), and adds a
   `<release>` to the metainfo, with one changelog bullet or paragraph per line of the notes,
   and points the download commands in `README.md` at the new release's files;
3. runs the tests (`tests/test_release.py` checks the five files agree), commits
   "Release 0.2.0" on a new `release-0.2.0` branch and makes an annotated `v0.2.0` tag;
4. asks before pushing that branch and the tag (`--yes` skips the question, `--no-push`
   stops after the local tag), then opens a pull request into `main` with `gh` and
   switches back to `main`.

`main` only takes changes through pull requests, so merge the release pull request once
its CI passes; that brings the version bump onto `main`. The release itself is built from
the tag and does not wait for the merge.

The pushed tag starts `.github/workflows/release.yml`. In a Fedora container it builds the
sdist, wheel, source RPM and noarch RPM (whose `%check` runs the whole suite against
Fedora's niri), then publishes a GitHub release with them attached. A second job then builds the
Arch package from the same tag in an `archlinux` container (`check()` runs the suite against
Arch's niri) and attaches the `.pkg.tar.zst` and the PKGBUILD to the release. If only that job
fails, open the run and use **Re-run failed jobs**. **Run workflow** starts from the first job,
which stops because the release already exists. The notes are the
tag's notes followed by GitHub's generated list of merged pull requests. The spec's
`Source` is GitHub's archive of the tag, so COPR can build it once the tag exists.

If a release fails after tagging, fix it and cut the next patch version rather than
moving a published tag.

## CI

`.github/workflows/ci.yml` runs `ruff check` and the test suite in a Fedora container on
every pull request and every push to `main`.
