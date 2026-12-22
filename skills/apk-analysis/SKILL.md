---
name: apk-analysis
description: >-
  Use whenever inspecting, extracting, merging, or decompiling Android APK,
  split-APK, .apks, or .xapk bundles in the workspace.
---

# APK / Split-APK (`.apks` / `.xapk`) Smart Handling

- `.apks` and `.xapk` are ZIP/split-APK bundles containing `base.apk` + config split APKs — `apktool` cannot decompile `.apks` directly; extract `base.apk` (via `unzip`, `7z`, or Python `zipfile`) first, or merge splits if requested (e.g. `APKEditor` / `apktool`), then run `apktool d` / `jadx` on `base.apk`.
- If `unzip` reports `"central directory missing"` or header errors, inspect the file type/size/magic bytes (`file`, `head -c 64`, `ls -lh`) and check if it is a split-APK directory, truncated download, or `7z`-recoverable archive before giving up.
