#!/usr/bin/env bash
set -euo pipefail

case "$RUNNER_OS/$RUNNER_ARCH" in
  Linux/*)
    sudo apt-get update
    sudo apt-get install -y ffmpeg
    ;;
  macOS/ARM64)
    brew install ffmpeg
    prefix=$(brew --prefix ffmpeg)
    printf '%s\n' "$prefix/bin" >> "$GITHUB_PATH"
    ;;
  macOS/X64)
    # Homebrew no longer builds bottles for the Intel macOS runner.
    tools=$(mktemp -d "$RUNNER_TEMP/videorebuild-ffmpeg.XXXXXX")
    curl --fail --silent --show-error --location --retry 3 \
      --proto '=https' --proto-redir '=https' \
      https://github.com/mamba-org/micromamba-releases/releases/download/2.10.0-0/micromamba-osx-64 \
      --output "$tools/micromamba"
    printf '%s  %s\n' 8421462a1ef1df9f7acd114f9e2a24c1332ce4f4e29f44465b4acb44e2755172 "$tools/micromamba" \
      | shasum -a 256 -c -
    chmod 0755 "$tools/micromamba"
    prefix="$tools/ffmpeg"
    "$tools/micromamba" --no-rc --root-prefix "$tools/mamba" create --yes --prefix "$prefix" \
      --override-channels --channel https://conda.anaconda.org/conda-forge 'ffmpeg=8.1.2=gpl_h3466ca8_109'
    test -x "$prefix/bin/ffmpeg"
    test -x "$prefix/bin/ffprobe"
    printf '%s\n' "$prefix/bin" >> "$GITHUB_PATH"
    ;;
  *)
    printf 'Unsupported FFmpeg runner: %s/%s\n' "$RUNNER_OS" "$RUNNER_ARCH" >&2
    exit 1
    ;;
esac
