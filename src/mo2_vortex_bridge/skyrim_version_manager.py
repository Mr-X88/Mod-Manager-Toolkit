"""Steam Skyrim SE version switching via the official Reliquary release.

The Bridge does not bundle Reliquary or its game content. On explicit user
request it downloads the signed Windows x64 app-image from the author's GitHub
release, verifies the ZIP against that release's SHA256SUMS, and drives the
unmodified Reliquary engine through its public Clojure API. Steam credentials
remain inside Reliquary's own config area; MVTB never reads or stores them.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from .localization import translate_source_text as _tr_source

import hashlib
import json
import os
import shutil
import stat
import tempfile
import re
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

GITHUB_RELEASE_API = "https://api.github.com/repos/halgari/reliquary/releases/latest"
RELIQUARY_CATALOG_URL = "https://raw.githubusercontent.com/halgari/reliquary/main/resources/catalog.edn"
MAX_RELEASE_JSON_BYTES = 2 * 1024 * 1024
MAX_CHECKSUM_BYTES = 1024 * 1024
MAX_CATALOG_BYTES = 4 * 1024 * 1024
MAX_RELIQUARY_ZIP_BYTES = 700 * 1024 * 1024
MAX_RELIQUARY_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024
MAX_RELIQUARY_ZIP_ENTRIES = 100_000
USER_AGENT = "Mod-Manager-Toolkit-Skyrim-Version-Manager"


@dataclass(frozen=True)
class ReliquaryRuntime:
    release_tag: str
    root: Path
    executable: Path
    java: Path
    jar: Path
    driver_dir: Path
    config_home: Path
    data_home: Path

    def environment(self) -> dict[str, str]:
        env = os.environ.copy()
        env["XDG_CONFIG_HOME"] = str(self.config_home)
        env["XDG_DATA_HOME"] = str(self.data_home)
        return env

    def command(self, *args: str) -> list[str]:
        classpath = os.pathsep.join((str(self.jar), str(self.driver_dir)))
        return [
            str(self.java), "-cp", classpath,
            "clojure.main", "-m", "mvtb.reliquary.driver", *map(str, args),
        ]


def default_manager_root() -> Path:
    # Keep the sizeable portable runtime and Steam session data local to this
    # Windows profile instead of roaming it across machines.
    appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "MO2VortexTransferBridge" / "SkyrimVersionManager"
    return Path.home() / "AppData" / "Roaming" / "MO2VortexTransferBridge" / "SkyrimVersionManager"


def _read_url(url: str, *, limit: int, timeout: float = 30.0,
              opener: Callable[..., Any] | None = None) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream, application/json, text/plain"},
    )
    open_url = opener or urllib.request.urlopen
    with open_url(request, timeout=timeout) as response:
        content_length = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
        if content_length:
            try:
                if int(content_length) > limit:
                    raise ValueError(f"Download is larger than the allowed limit ({limit} bytes).")
            except ValueError as exc:
                if "larger than" in str(exc):
                    raise
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"Download exceeded the allowed limit ({limit} bytes).")
    return raw


def _download_url(url: str, destination: Path, *, limit: int,
                  progress: Callable[[str], None] | None = None,
                  opener: Callable[..., Any] | None = None) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    open_url = opener or urllib.request.urlopen
    destination.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with open_url(request, timeout=60.0) as response, destination.open("wb") as handle:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError(f"Download exceeded the allowed limit ({limit} bytes).")
            handle.write(chunk)
            if progress:
                progress(_tr_source("Downloading Reliquary: {size:.0f} MiB", size=total / (1024 * 1024)))
    return total


def _parse_release(release: dict[str, Any]) -> tuple[str, str, str]:
    tag = str(release.get("tag_name") or "").strip()
    assets = release.get("assets")
    if not tag or not isinstance(assets, list):
        raise ValueError(_tr_source('GitHub hat keine gültigen Reliquary-Release-Metadaten geliefert.'))
    zip_asset = next((a for a in assets if isinstance(a, dict)
                      and str(a.get("name", "")).endswith("-win-x64.zip")), None)
    sums_asset = next((a for a in assets if isinstance(a, dict)
                       and str(a.get("name", "")).upper() == "SHA256SUMS"), None)
    if not zip_asset or not sums_asset:
        raise ValueError(_tr_source('Das Reliquary-Release enthält kein Windows-x64-Paket mit SHA256SUMS.'))
    zip_name = str(zip_asset.get("name") or "")
    zip_url = str(zip_asset.get("browser_download_url") or "")
    sums_url = str(sums_asset.get("browser_download_url") or "")
    if not zip_name or not zip_url.startswith("https://github.com/") or not sums_url.startswith("https://github.com/"):
        raise ValueError(_tr_source('Die Download-URLs des Reliquary-Releases sind ungültig.'))
    size = int(zip_asset.get("size") or 0)
    if size < 1 or size > MAX_RELIQUARY_ZIP_BYTES:
        raise ValueError(_tr_source('Die Größe des Reliquary-Pakets liegt außerhalb des Sicherheitslimits.'))
    return zip_name, zip_url, sums_url


def _expected_sha256(sums_text: str, zip_name: str) -> str:
    for line in sums_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, filename = parts
        filename = filename.lstrip("* ").strip()
        if Path(filename).name == zip_name and len(digest) == 64:
            try:
                int(digest, 16)
            except ValueError:
                continue
            return digest.casefold()
    raise ValueError(_tr_source('SHA256SUMS enthält keinen Hash für {__mvtb_0}.', __mvtb_0=zip_name))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compare_build_versions(left: str | None, right: str | None) -> int | None:
    """Compare numeric version/build labels; None means comparison is unknown."""
    if not left or not right:
        return None
    left_parts = tuple(int(item) for item in re.findall(r"\d+", str(left)))
    right_parts = tuple(int(item) for item in re.findall(r"\d+", str(right)))
    if not left_parts or not right_parts:
        return None
    width = max(len(left_parts), len(right_parts))
    left_parts += (0,) * (width - len(left_parts))
    right_parts += (0,) * (width - len(right_parts))
    return (left_parts > right_parts) - (left_parts < right_parts)


def _safe_extract(zip_path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    base = destination.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_RELIQUARY_ZIP_ENTRIES:
            raise ValueError(_tr_source('Das Reliquary-ZIP enthält zu viele Dateieinträge.'))
        unpacked_size = sum(int(info.file_size) for info in entries)
        if unpacked_size > MAX_RELIQUARY_UNPACKED_BYTES:
            raise ValueError(_tr_source('Das entpackte Reliquary-Paket überschreitet das Sicherheitslimit.'))
        for info in entries:
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/") or ".." in name.split("/"):
                raise ValueError(_tr_source('Das Reliquary-ZIP enthält einen unsicheren Dateipfad.'))
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise ValueError(_tr_source('Das Reliquary-ZIP enthält einen symbolischen Link; Entpacken wurde abgebrochen.'))
            target = (destination / name).resolve()
            if target != base and base not in target.parents:
                raise ValueError(_tr_source('Das Reliquary-ZIP versucht, außerhalb des Zielordners zu schreiben.'))
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as source, target.open("wb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)


def _find_app_root(folder: Path) -> tuple[Path, Path, Path, Path] | None:
    for executable in folder.rglob("Reliquary.exe"):
        root = executable.parent
        java = root / "runtime" / "bin" / "java.exe"
        jar = root / "app" / "reliquary.jar"
        if executable.is_file() and java.is_file() and jar.is_file():
            return root, executable, java, jar
    return None


def _runtime_from_root(root: Path, tag: str, base: Path) -> ReliquaryRuntime | None:
    found = _find_app_root(root)
    if not found:
        return None
    app_root, executable, java, jar = found
    xdg_config = base / "reliquary-user" / "xdg-config"
    xdg_data = base / "reliquary-user" / "xdg-data"
    driver_dir = base / "driver-classpath"
    driver_file = driver_dir / "mvtb" / "reliquary" / "driver.clj"
    driver_file.parent.mkdir(parents=True, exist_ok=True)
    driver_file.write_text(RELIQUARY_DRIVER_SOURCE, encoding="utf-8")
    return ReliquaryRuntime(tag, app_root, executable, java, jar, driver_dir,
                            xdg_config, xdg_data)


def _cached_runtime(base: Path) -> ReliquaryRuntime | None:
    tools = base / "tools"
    if not tools.is_dir():
        return None
    candidates = sorted(tools.glob("Reliquary-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        marker = path / "mvtb-runtime.json"
        try:
            metadata = json.loads(marker.read_text(encoding="utf-8"))
            tag = str(metadata.get("tag") or path.name.removeprefix("Reliquary-"))
        except (OSError, ValueError, TypeError):
            tag = path.name.removeprefix("Reliquary-")
        runtime = _runtime_from_root(path, tag, base)
        if runtime:
            return runtime
    return None


def _refresh_catalog(runtime: ReliquaryRuntime, progress: Callable[[str], None] | None = None,
                     opener: Callable[..., Any] | None = None) -> None:
    catalog_path = runtime.data_home / "reliquary" / "catalog.edn"
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        raw = _read_url(RELIQUARY_CATALOG_URL, limit=MAX_CATALOG_BYTES, timeout=20.0, opener=opener)
        text = raw.decode("utf-8-sig")
        if ":schema-version 1" not in text or ":games [" not in text:
            raise ValueError("Die heruntergeladene Reliquary-Versionsliste hat ein unbekanntes Format.")
        temp = catalog_path.with_suffix(".edn.tmp")
        temp.write_bytes(raw)
        os.replace(temp, catalog_path)
        if progress:
            progress(_tr_source('Aktueller Steam-Versionskatalog geladen.'))
    except (OSError, urllib.error.URLError, TimeoutError, ValueError, UnicodeError) as exc:
        if catalog_path.is_file() and catalog_path.stat().st_size > 0:
            if progress:
                progress(_tr_source('Online-Katalog nicht erreichbar; zwischengespeicherter Katalog wird verwendet ({__mvtb_0}).', __mvtb_0=type(exc).__name__))
            return
        # The official Reliquary app-image carries its own catalog. Its loader
        # chooses the newest of bundled and cached data, so a first-run network
        # failure need not block version detection.
        if progress:
            progress(_tr_source('Online-Katalog nicht erreichbar; Reliquary verwendet seinen mitgelieferten Versionskatalog ({__mvtb_0}).', __mvtb_0=type(exc).__name__))
        return


def ensure_reliquary_runtime(*, progress: Callable[[str], None] | None = None,
                             base_dir: Path | None = None,
                             opener: Callable[..., Any] | None = None) -> ReliquaryRuntime:
    """Install or reuse the verified official Windows-x64 Reliquary app-image."""
    if os.name != "nt":
        raise RuntimeError(_tr_source('Der integrierte Skyrim-Versionswechsel benötigt Windows 64-bit und Steam.'))
    base = Path(base_dir or default_manager_root())
    tools = base / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    cached = _cached_runtime(base)
    if progress:
        progress(_tr_source('Prüfe aktuelle Reliquary-Version …'))
    try:
        release_raw = _read_url(GITHUB_RELEASE_API, limit=MAX_RELEASE_JSON_BYTES, timeout=20.0, opener=opener)
        release = json.loads(release_raw.decode("utf-8"))
        if not isinstance(release, dict):
            raise ValueError(_tr_source('GitHub hat ein ungültiges Release-Objekt geliefert.'))
        tag = str(release.get("tag_name") or "").strip()
        if not re.fullmatch(r"v?[A-Za-z0-9][A-Za-z0-9._-]{0,79}", tag):
            raise ValueError(_tr_source('GitHub hat einen ungültigen Reliquary-Release-Tag geliefert.'))
        zip_name, zip_url, sums_url = _parse_release(release)
    except (OSError, urllib.error.URLError, TimeoutError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        if cached:
            if progress:
                progress(_tr_source('GitHub nicht erreichbar; installierte Reliquary-Version {__mvtb_0} wird weiterverwendet.', __mvtb_0=cached.release_tag))
            _refresh_catalog(cached, progress, opener)
            return cached
        raise RuntimeError(_tr_source('Das aktuelle Reliquary-Release konnte nicht ermittelt werden: {__mvtb_0}', __mvtb_0=exc)) from exc

    target = tools / f"Reliquary-{tag.lstrip('v')}"
    marker = target / "mvtb-runtime.json"
    if target.is_dir() and marker.is_file():
        runtime = _runtime_from_root(target, tag, base)
        if runtime:
            _refresh_catalog(runtime, progress, opener)
            return runtime

    if progress:
        progress(f"Lade Reliquary {tag} (Windows x64) herunter …")
    stage = Path(tempfile.mkdtemp(prefix=".reliquary-stage-", dir=str(tools)))
    zip_path = stage / zip_name
    try:
        _download_url(zip_url, zip_path, limit=MAX_RELIQUARY_ZIP_BYTES, progress=progress, opener=opener)
        sums_raw = _read_url(sums_url, limit=MAX_CHECKSUM_BYTES, timeout=30.0, opener=opener)
        sums_text = sums_raw.decode("utf-8-sig")
        expected = _expected_sha256(sums_text, zip_name)
        digest = _sha256_file(zip_path)
        if digest.casefold() != expected:
            raise RuntimeError(_tr_source('Die SHA-256-Prüfung des Reliquary-Downloads ist fehlgeschlagen; ZIP wird verworfen.'))
        extract_dir = stage / "extract"
        if progress:
            progress(_tr_source('Prüfe und entpacke das signierte Reliquary-Paket …'))
        _safe_extract(zip_path, extract_dir)
        found = _find_app_root(extract_dir)
        if not found:
            raise RuntimeError(_tr_source('Im Reliquary-Paket fehlen Reliquary.exe, app/reliquary.jar oder runtime/bin/java.exe.'))
        package_root = found[0]
        if target.exists():
            shutil.rmtree(target)
        os.replace(package_root, target)
        (target / "mvtb-runtime.json").write_text(
            json.dumps({"tag": tag, "sha256": digest, "source": "https://github.com/halgari/reliquary"}, indent=2),
            encoding="utf-8",
        )
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    runtime = _runtime_from_root(target, tag, base)
    if not runtime:
        raise RuntimeError(_tr_source('Reliquary wurde installiert, aber seine Windows-Laufzeit ist unvollständig.'))
    _refresh_catalog(runtime, progress, opener)
    return runtime


RELIQUARY_DRIVER_SOURCE = r'''(ns mvtb.reliquary.driver
  (:require [clojure.string :as str]
            [reliquary.catalog :as catalog]
            [reliquary.session :as session]
            [reliquary.steam.local :as local]
            [reliquary.switch :as switch])
  (:import (java.util Base64)
           (java.nio.charset StandardCharsets)))

(defn enc [v]
  (.encodeToString (Base64/getEncoder)
                   (.getBytes (str (or v "")) StandardCharsets/UTF_8)))
(defn emit [kind & values]
  (println (str/join "\t" (cons kind (map enc values))))
  (flush))
(defn game! []
  (or (some #(when (= 489830 (:appid %)) %) (:games (catalog/load!)))
      (throw (ex-info "reliquary-game-not-in-catalog" {}))))
(defn identified [root game]
  (let [candidates (local/catalog-candidates (:versions game))
        paths (vec (distinct (mapcat #(keys (:files %)) candidates)))
        hashes (local/hash-paths root paths {})]
    (local/identify hashes candidates)))
(defn emit-versions [game]
  (doseq [v (:versions game)]
    (emit "VERSION" (:id v) (:label v) (:build v) (:date v) (:bytes v))))
(defn do-identify [root]
  (let [game (game!)
        result (identified root game)
        v (:version result)
        evidence (:evidence result)]
    (emit-versions game)
    (if v
      (emit "CURRENT" (:id v) (:label v) (name (:confidence result))
            (:exe-matched evidence) (:exe-mismatched evidence))
      (emit "CURRENT" "" "" "unknown"
            (:exe-matched evidence) (:exe-mismatched evidence)))))
(defn do-status []
  (let [s (session/open!)]
    (try (emit "STEAM" "online" (:steamid s))
         (finally (session/close! s)))))
(defn do-download [destination target-id]
  (let [game (game!)
        target (some #(when (= target-id (:id %)) %) (:versions game))]
    (when-not target
      (throw (ex-info "reliquary-target-version-missing" {})))
    (let [dest-file (java.io.File. destination)
          _ (.mkdirs dest-file)
          steam (session/open!)]
      (try
        (let [last-progress (atom {:phase nil :done 0})
              plan
              (switch/run!
               {:session steam
                :game game
                :install {:path destination}
                :from nil
                :to target
                :on-plan (fn [p]
                           (emit "PLAN" (:fetch-bytes p) (:copy-bytes p)
                                 (count (:in-place p)) (count (:copy p)) (count (:fetch p)))
                           (when-not (= "yes" (some-> (read-line) str/trim str/lower-case))
                             (throw (ex-info "reliquary-user-cancelled" {:mvtb/cancelled true}))))
                :on-progress (fn [p]
                               (let [phase (:phase p)
                                     done (long (or (:done p) 0))
                                     total (long (or (:total p) 0))
                                     previous @last-progress]
                                 (when (or (not= phase (:phase previous))
                                           (>= (- done (long (:done previous))) (* 32 1024 1024))
                                           (and (pos? total) (>= done total)))
                                   (reset! last-progress {:phase phase :done done})
                                   (emit "PROGRESS" (name phase) done total))))
                :abort? (constantly false)})]
          (emit "DONE" (:label target) (:fetch-bytes plan) (:copy-bytes plan) destination))
        (finally (session/close! steam))))))
(defn do-switch [root target-id]
  (let [game (game!)
        target (some #(when (= target-id (:id %)) %) (:versions game))]
    (when-not target
      (throw (ex-info "reliquary-target-version-missing" {})))
    (let [current (:version (identified root game))
          steam (session/open!)]
      (try
        (let [last-progress (atom {:phase nil :done 0})
              plan
              (switch/run!
               {:session steam
                :game game
                :install {:path root}
                :from current
                :to target
                :on-plan (fn [p]
                           (emit "PLAN" (:fetch-bytes p) (:copy-bytes p)
                                 (count (:in-place p)) (count (:copy p)) (count (:fetch p)))
                           (when-not (= "yes" (some-> (read-line) str/trim str/lower-case))
                             (throw (ex-info "reliquary-user-cancelled" {:mvtb/cancelled true}))))
                :on-progress (fn [p]
                               (let [phase (:phase p)
                                     done (long (or (:done p) 0))
                                     total (long (or (:total p) 0))
                                     previous @last-progress]
                                 ;; Avoid flooding the Tkinter event queue: emit each
                                 ;; phase change, completion, or additional 32 MiB.
                                 (when (or (not= phase (:phase previous))
                                           (>= (- done (long (:done previous))) (* 32 1024 1024))
                                           (and (pos? total) (>= done total)))
                                   (reset! last-progress {:phase phase :done done})
                                   (emit "PROGRESS" (name phase) done total))))
                :abort? (constantly false)})]
          (emit "DONE" (:label target) (:fetch-bytes plan) (:copy-bytes plan)))
        (finally (session/close! steam))))))
(defn -main [& args]
  (try
    (case (first args)
      "identify" (do-identify (second args))
      "status" (do-status)
      "download" (do-download (second args) (nth args 2 nil))
      "switch" (do-switch (second args) (nth args 2 nil))
      (throw (ex-info "reliquary-unknown-command" {})))
    (shutdown-agents)
    (catch clojure.lang.ExceptionInfo e
      (if (:mvtb/cancelled (ex-data e))
        (emit "CANCELLED")
        (emit "ERROR" (or (ex-message e) "reliquary-generic-error")))
      (System/exit (if (:mvtb/cancelled (ex-data e)) 0 1)))
    (catch Throwable e
      (emit "ERROR" (or (.getMessage e) (.getName (class e)) "reliquary-unknown-error"))
      (System/exit 2))))
'''
