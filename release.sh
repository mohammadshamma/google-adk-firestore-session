#!/usr/bin/env bash
set -euo pipefail

# Two-step release helper:
#   ./release.sh <version>        Prepare a version-bump branch and PR (never self-merges).
#   ./release.sh --tag <version>  Tag the merged version-bump commit on main and push the tag.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$SCRIPT_DIR"

usage() {
  echo "Usage:"
  echo "  ./release.sh <version>        Create release branch and PR (e.g. ./release.sh 0.2.1)"
  echo "  ./release.sh --tag <version>  Tag merged release on main   (e.g. ./release.sh --tag 0.2.1)"
}

MODE="pr"
if [ $# -eq 1 ]; then
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --*)
      usage >&2
      exit 1
      ;;
    *)
      VERSION="$1"
      ;;
  esac
elif [ $# -eq 2 ] && [ "$1" = "--tag" ]; then
  MODE="tag"
  VERSION="$2"
else
  usage >&2
  exit 1
fi

# Validate semver-like format (e.g. 0.2.0, 1.0.0, 1.2.3)
if ! echo "$VERSION" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  echo "Error: Version must be in semver format (e.g. 0.2.0)" >&2
  exit 1
fi

# Read current version from pyproject.toml
CURRENT=$(sed -nE 's/^version = "([0-9]+\.[0-9]+\.[0-9]+)"$/\1/p' pyproject.toml | head -n1)
if [ -z "$CURRENT" ]; then
  echo "Error: Could not read current version from pyproject.toml" >&2
  exit 1
fi

# Ensure working tree is clean
if [ -n "$(git status --porcelain)" ]; then
  echo "Error: Working tree is not clean. Commit or stash changes first." >&2
  exit 1
fi

# Ensure we're on the main branch
BRANCH=$(git rev-parse --abbrev-ref HEAD)
if [ "$BRANCH" != "main" ]; then
  echo "Error: Must be on the main branch (currently on '$BRANCH')" >&2
  exit 1
fi

# Ensure main is up to date
git fetch origin main
LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse origin/main)
if [ "$LOCAL" != "$REMOTE" ]; then
  echo "Error: Local main is not up to date with origin/main. Run 'git pull' first." >&2
  exit 1
fi

# Prefix tags and release branches when invoked from a repository subdirectory
# (e.g. "pkg/" -> "pkg/v0.2.1"), or empty at a standalone repository root ("v0.2.1").
TAG_PREFIX=$(git rev-parse --show-prefix)
TAG="${TAG_PREFIX}v${VERSION}"
RELEASE_BRANCH="release/${TAG_PREFIX}v${VERSION}"

# Ensure tag does not already exist locally or on origin
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  echo "Error: Tag '$TAG' already exists locally." >&2
  exit 1
fi
if [ -n "$(git ls-remote --tags origin "refs/tags/$TAG")" ]; then
  echo "Error: Tag '$TAG' already exists on origin." >&2
  exit 1
fi

if [ "$MODE" = "tag" ]; then
  if [ "$CURRENT" != "$VERSION" ]; then
    echo "Error: pyproject.toml version is $CURRENT, expected $VERSION. Merge the release PR before tagging." >&2
    exit 1
  fi

  echo ""
  echo "Will tag and push merged release v$VERSION:"
  echo "  - Tag commit $LOCAL on main as '$TAG'"
  echo "  - Push 'refs/tags/$TAG' to origin"
  echo ""
  read -rp "Proceed? [y/N] " confirm
  if [[ "$confirm" != [yY] ]]; then
    echo "Aborted."
    exit 1
  fi

  git tag "$TAG"
  git push origin "refs/tags/$TAG"

  echo ""
  echo "Tag '$TAG' pushed. The release workflow will handle the rest."
  exit 0
fi

IFS='.' read -r CUR_MAJOR CUR_MINOR CUR_PATCH <<< "$CURRENT"
IFS='.' read -r NEW_MAJOR NEW_MINOR NEW_PATCH <<< "$VERSION"

# Validate the new version is a single-increment bump:
#   major bump: major+1, minor=0, patch=0
#   minor bump: same major, minor+1, patch=0
#   patch bump: same major, same minor, patch+1
VALID=false
if [ "$NEW_MAJOR" -eq $((CUR_MAJOR + 1)) ] && [ "$NEW_MINOR" -eq 0 ] && [ "$NEW_PATCH" -eq 0 ]; then
  VALID=true  # major bump
elif [ "$NEW_MAJOR" -eq "$CUR_MAJOR" ] && [ "$NEW_MINOR" -eq $((CUR_MINOR + 1)) ] && [ "$NEW_PATCH" -eq 0 ]; then
  VALID=true  # minor bump
elif [ "$NEW_MAJOR" -eq "$CUR_MAJOR" ] && [ "$NEW_MINOR" -eq "$CUR_MINOR" ] && [ "$NEW_PATCH" -eq $((CUR_PATCH + 1)) ]; then
  VALID=true  # patch bump
fi

if [ "$VALID" = false ]; then
  echo "Error: Version $VERSION is not a valid increment from $CURRENT" >&2
  echo "Valid next versions:" >&2
  echo "  $((CUR_MAJOR + 1)).0.0  (major)" >&2
  echo "  $CUR_MAJOR.$((CUR_MINOR + 1)).0  (minor)" >&2
  echo "  $CUR_MAJOR.$CUR_MINOR.$((CUR_PATCH + 1))  (patch)" >&2
  exit 1
fi

if git show-ref --verify --quiet "refs/heads/$RELEASE_BRANCH"; then
  echo "Error: Local branch '$RELEASE_BRANCH' already exists." >&2
  exit 1
fi
if [ -n "$(git ls-remote --heads origin "refs/heads/$RELEASE_BRANCH")" ]; then
  echo "Error: Remote branch '$RELEASE_BRANCH' already exists on origin." >&2
  exit 1
fi
if ! command -v gh >/dev/null 2>&1; then
  echo "Error: gh CLI is required to open the release PR." >&2
  exit 1
fi
if [ -f "uv.lock" ] && ! command -v uv >/dev/null 2>&1; then
  echo "Error: uv.lock exists but 'uv' is not installed; install uv so uv.lock stays in sync." >&2
  exit 1
fi

echo ""
echo "Will prepare release PR for v$VERSION:"
echo "  - Create branch '$RELEASE_BRANCH' with version bump"
echo "  - Open a pull request (does not self-merge)"
echo "  - After CI passes and the PR is merged, tag with: ./release.sh --tag $VERSION"
echo ""
read -rp "Proceed? [y/N] " confirm
if [[ "$confirm" != [yY] ]]; then
  echo "Aborted."
  exit 1
fi

# Create release branch, bump version in pyproject.toml (and uv.lock if present)
git checkout -b "$RELEASE_BRANCH"
python3 -c '
import pathlib, re, sys
p = pathlib.Path("pyproject.toml")
text = p.read_text(encoding="utf-8")
updated, n = re.subn(
    r"^(version\s*=\s*\")[^\"]+(\")",
    lambda m: f"{m.group(1)}{sys.argv[1]}{m.group(2)}",
    text,
    count=1,
    flags=re.MULTILINE,
)
if n != 1:
    raise SystemExit("Error: could not update version in pyproject.toml")
p.write_text(updated, encoding="utf-8")
' "$VERSION"

git add pyproject.toml
if [ -f "uv.lock" ]; then
  uv lock --offline >/dev/null 2>&1 || uv lock
  git add uv.lock
fi

git commit -m "Bump version to $VERSION"
git push origin "$RELEASE_BRANCH"

PR_URL=$(gh pr create --title "Bump version to $VERSION" --body "Release v$VERSION" --base main --head "$RELEASE_BRANCH")
git checkout main

echo ""
echo "Created PR: $PR_URL"
echo "Next, after CI passes and the PR is merged:"
echo "  git pull origin main"
echo "  ./release.sh --tag $VERSION"
