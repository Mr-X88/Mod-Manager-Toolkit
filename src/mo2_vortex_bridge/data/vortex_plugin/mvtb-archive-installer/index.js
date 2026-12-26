"use strict";

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");

const TERMINAL = new Set(["completed", "failed", "cancelled"]);
const POLL_DELAY_MS = 1800;

function readJson(filePath) {
  try {
    return JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch (error) {
    if (error && error.code === "ENOENT") return null;
    throw error;
  }
}

function writeJsonAtomic(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const temporary = `${filePath}.${process.pid}.tmp`;
  fs.writeFileSync(temporary, `${JSON.stringify(value, null, 2)}\n`, "utf8");
  fs.renameSync(temporary, filePath);
}

// The Toolkit requests cancellation with a separate file. This extension holds
// the queue in memory during an install and rewrites queue.json afterwards, so
// a flag stored in queue.json itself would be lost.
function isCancelRequested(queuePath, payload) {
  if (fs.existsSync(path.join(path.dirname(queuePath), "cancel.json"))) payload.cancelRequested = true;
  return payload.cancelRequested === true;
}

function normalizeStatus(value) {
  return String(value || "queued").toLowerCase();
}

function isValidFomodChoices(value) {
  if (!value || value.type !== "fomod" || !Array.isArray(value.options) || value.options.length === 0) return false;
  return value.options.every((step) => {
    if (!step || typeof step.name !== "string" || !Array.isArray(step.groups)) return false;
    return step.groups.every((group) => {
      if (!group || typeof group.name !== "string" || !Array.isArray(group.choices)) return false;
      const seen = new Set();
      return group.choices.every((choice) => {
        if (!choice || typeof choice.name !== "string" || !Number.isInteger(choice.idx) || choice.idx < 0) return false;
        if (seen.has(choice.idx)) return false;
        seen.add(choice.idx);
        return true;
      });
    });
  });
}

function fileMd5(filePath) {
  const hash = crypto.createHash("md5");
  const stream = fs.createReadStream(filePath);
  return new Promise((resolve, reject) => {
    stream.on("data", (chunk) => hash.update(chunk));
    stream.on("error", reject);
    stream.on("end", () => resolve(hash.digest("hex")));
  });
}

async function getOrImportDownload(api, archivePath, gameId, queueRoot, jobId) {
  const state = api.getState();
  const downloads = state?.persistent?.downloads?.files || {};
  const sourceName = path.basename(archivePath);
  const sourceMd5 = await fileMd5(archivePath);
  const existing = Object.values(downloads).find((download) =>
    download && download.state === "finished" &&
    path.basename(String(download.localPath || "")).toLowerCase() === sourceName.toLowerCase() &&
    (Array.isArray(download.game) ? download.game : [download.game]).includes(gameId) &&
    String(download.fileMD5 || "").toLowerCase() === sourceMd5,
  );
  if (existing && existing.id) {
    return String(existing.id);
  }

  // Vortex's import-downloads event copies/moves the archive into its configured
  // Downloads folder and registers a normal local download record. Never hand
  // Vortex the source manager's original archive: import a temporary copy.
  const importRoot = path.join(queueRoot, "imports");
  fs.mkdirSync(importRoot, { recursive: true });
  const importPath = path.join(importRoot, sourceName);
  fs.copyFileSync(archivePath, importPath);
  try {
    const ids = await new Promise((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          reject(new Error("Vortex did not finish importing the local archive."));
        }
      }, 120000);
      try {
        api.events.emit("import-downloads", [importPath], (result) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          resolve(Array.isArray(result) ? result : []);
        }, true);
      } catch (error) {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          reject(error);
        }
      }
    });
    const downloadId = ids.find((id) => typeof id === "string" && id.length > 0);
    if (!downloadId) throw new Error("Vortex did not register the imported archive as a download.");
    const registered = api.getState()?.persistent?.downloads?.files?.[downloadId];
    if (!registered || registered.state !== "finished") {
      throw new Error("Vortex registered the local archive but did not mark it as finished.");
    }
    return downloadId;
  } finally {
    try { if (fs.existsSync(importPath)) fs.unlinkSync(importPath); } catch (_) { /* Vortex may already have moved it. */ }
  }
}


function downloadIdentity(download) {
  const modInfo = download?.modInfo || download?.attributes?.modInfo || {};
  const meta = modInfo?.meta || download?.meta || {};
  const details = meta?.details || {};
  const nexus = modInfo?.nexus?.ids || download?.nexus?.ids || {};
  const modId = details.modId ?? meta.modId ?? nexus.modId ?? download?.modId ?? download?.nexusModId;
  const fileId = details.fileId ?? meta.fileId ?? nexus.fileId ?? download?.fileId ?? download?.nexusFileId;
  return { modId: String(modId ?? ""), fileId: String(fileId ?? "") };
}

function wait(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function verifyDownloadedFile(download, queuePayload, job) {
  const localPath = String(download?.localPath || "").trim();
  if (!localPath) throw new Error("Vortex marked the Nexus download finished but did not expose a localPath.");
  const downloadRoot = String(queuePayload?.targetDownloadDirectory || "").trim();
  const gameId = String(queuePayload?.targetGameId || "");
  const candidates = [];
  if (path.isAbsolute(localPath)) candidates.push(localPath);
  if (downloadRoot) {
    candidates.push(path.join(downloadRoot, localPath));
    candidates.push(path.join(downloadRoot, gameId, localPath));
    candidates.push(path.join(downloadRoot, path.basename(localPath)));
    candidates.push(path.join(downloadRoot, gameId, path.basename(localPath)));
  }
  let archivePath = null;
  for (const candidate of candidates) {
    try {
      const resolved = path.resolve(candidate);
      if (fs.existsSync(resolved) && fs.lstatSync(resolved).isFile() && !fs.lstatSync(resolved).isSymbolicLink()) {
        archivePath = resolved;
        break;
      }
    } catch (_) { /* Try the next Vortex download path representation. */ }
  }
  if (!archivePath) throw new Error(`Could not resolve Vortex's completed archive path: ${localPath}`);
  const expectedName = path.basename(String(job.expectedArchiveFileName || job.sourceArchiveFileName || ""));
  if (expectedName && path.basename(archivePath).toLowerCase() !== expectedName.toLowerCase()) {
    throw new Error(`Downloaded archive filename does not match the source metadata: ${path.basename(archivePath)}`);
  }
  const stat = fs.statSync(archivePath);
  const expectedSize = Number(job.expectedFileSize || 0);
  if (Number.isFinite(expectedSize) && expectedSize > 0 && stat.size !== expectedSize) {
    throw new Error("Downloaded archive size does not match the source metadata.");
  }
  const expectedMd5 = String(job.expectedFileMD5 || "").trim().toLowerCase();
  if (expectedMd5) {
    const actualMd5 = await fileMd5(archivePath);
    if (actualMd5.toLowerCase() !== expectedMd5) throw new Error("Downloaded archive MD5 does not match the source metadata.");
  }
  return archivePath;
}

async function downloadNativeNexusArchive(api, queuePath, queuePayload, job) {
  const gameId = String(queuePayload.targetGameId || "");
  const modId = String(job.nexusModId || "");
  const fileId = String(job.nexusFileId || "");
  if (!gameId || !/^\d+$/.test(modId) || !/^\d+$/.test(fileId) || Number(modId) <= 0 || Number(fileId) <= 0) {
    throw new Error("A native Vortex Nexus download requires a valid game ID and exact positive mod/file ID pair.");
  }
  if (typeof api.emitAndAwait !== "function") {
    throw new Error("This Vortex version does not expose the asynchronous nexus-download event required by the Toolkit queue.");
  }
  // Existing finished downloads can be reused only when their persisted Nexus
  // identity exactly equals the requested pair; filename equality is not used.
  job.status = "downloading";
  job.downloadRequestedAt = new Date().toISOString();
  queuePayload.updatedAt = job.downloadRequestedAt;
  writeJsonAtomic(queuePath, queuePayload);
  // Vortex routes this through its authenticated Nexus integration and its
  // native download manager. The event request completing is not assumed to
  // mean the file has finished; we wait for a new exact-ID finished row.
  const requestResult = await api.emitAndAwait("nexus-download", gameId, modId, fileId);
  const requestedDownloadId = typeof requestResult === "string" || typeof requestResult === "number"
    ? String(requestResult)
    : String(requestResult?.downloadId || requestResult?.id || "");
  const deadline = Date.now() + 30 * 60 * 1000;
  while (Date.now() < deadline) {
    const latest = api.getState();
    const downloads = latest?.persistent?.downloads?.files || {};
    const candidates = Object.entries(downloads).filter(([id, download]) => {
      if (!download) return false;
      const identity = downloadIdentity(download);
      return identity.modId === modId && identity.fileId === fileId
        && (!requestedDownloadId || String(id) === requestedDownloadId);
    });
    // Some Vortex releases attach the record after the event request resolves;
    // require exact file identity and a finished state, not just a filename.
    const finished = candidates.filter(([, download]) => String(download.state || "").toLowerCase() === "finished");
    if (finished.length > 1) throw new Error("Vortex returned multiple finished downloads for the same Nexus mod/file ID pair; refusing to guess.");
    if (finished.length === 1) {
      const [downloadId, download] = finished[0];
      const archivePath = await verifyDownloadedFile(download, queuePayload, job);
      return { downloadId: String(downloadId), archivePath };
    }
    if (isCancelRequested(queuePath, queuePayload)) {
      // Do not install after cancellation. Leave the native download itself
      // under Vortex's control, then mark the queued job cancelled.
      throw new Error("Cancelled by the Mod Manager Toolkit user while the native Vortex download was pending.");
    }
    await wait(1500);
  }
  throw new Error("Timed out waiting for Vortex's native Nexus download to finish and expose its exact file identity.");
}

function init(context) {
  const api = context.api;
  const queueRoot = path.resolve(__dirname, "..", "..", "mvtb-archive-installer");
  const queuePath = path.join(queueRoot, "queue.json");
  let busy = false;
  let disposed = false;
  let timer = null;

  const schedule = (delay = POLL_DELAY_MS) => {
    if (disposed || timer !== null) return;
    timer = setTimeout(() => {
      timer = null;
      void processQueue();
    }, delay);
  };

  const updateJob = (payload, job, status, extra = {}) => {
    job.status = status;
    Object.assign(job, extra);
    payload.updatedAt = new Date().toISOString();
    writeJsonAtomic(queuePath, payload);
  };

  const processQueue = async () => {
    if (busy || disposed) return;
    busy = true;
    try {
      const payload = readJson(queuePath);
      if (!payload || payload.schema !== 1 || !Array.isArray(payload.jobs) || payload.finished === true) {
        return;
      }
      if (payload.downloadsPrepared !== true && !payload.phase) payload.phase = "downloading";

      // Do not resume a half-finished native installation after a Vortex restart.
      // Its result must be verified manually; automatically replaying it could
      // install a duplicate or overwrite a mod that was already installed.
      let recoveredInterrupted = false;
      for (const job of payload.jobs) {
        if (normalizeStatus(job.status) === "installing") {
          updateJob(payload, job, "failed", {
            error: "Vortex was closed while this native installation was running. Verify the mod in Vortex before retrying.",
            interrupted: true,
          });
          recoveredInterrupted = true;
        } else if (normalizeStatus(job.status) === "downloading") {
          updateJob(payload, job, "failed", {
            error: "Vortex was closed while the native Nexus download was running. Verify the download in Vortex before retrying; the Toolkit will not start a duplicate automatically.",
            interrupted: true,
          });
          recoveredInterrupted = true;
        }
      }

      // Handle cancellation before the game check: a queue that waits for another
      // game must be cancellable too.
      if (isCancelRequested(queuePath, payload)) {
        delete payload.waitingForGame;
        for (const job of payload.jobs) {
          if (["queued", "retry"].includes(normalizeStatus(job.status))) {
            job.status = "cancelled";
            job.error = "Cancelled by the Mod Manager Toolkit user.";
            job.finishedAt = new Date().toISOString();
          }
        }
        payload.finished = payload.jobs.every((job) => TERMINAL.has(normalizeStatus(job.status)));
        payload.cancelledByBridge = true;
        payload.finishedAt = new Date().toISOString();
        writeJsonAtomic(queuePath, payload);
        return;
      }

      const gameId = String(payload.targetGameId || "");
      const state = api.getState();
      const activeGame = String(state?.settings?.gameMode?.current || "");
      if (!gameId || activeGame !== gameId) {
        payload.waitingForGame = gameId;
        payload.updatedAt = new Date().toISOString();
        writeJsonAtomic(queuePath, payload);
        schedule(2500);
        return;
      }
      delete payload.waitingForGame;

      // Phase 1 is download-only. Finish every required Nexus archive through
      // Vortex's own authenticated download manager before any install starts.
      // This keeps archive acquisition separate from the native install queue.
      if (payload.downloadsPrepared !== true) {
        const nextDownload = payload.jobs.find((job) =>
          ["queued", "retry"].includes(normalizeStatus(job.status))
          && job.downloadRequired === true
          && !String(job.archivePath || "").trim(),
        );
        if (nextDownload) {
          try {
            const downloaded = await downloadNativeNexusArchive(api, queuePath, payload, nextDownload);
            nextDownload.archivePath = downloaded.archivePath;
            nextDownload.downloadRequired = false;
            nextDownload.downloadVerified = true;
            nextDownload.nativeDownloadId = downloaded.downloadId;
            updateJob(payload, nextDownload, "queued", {
              archivePath: downloaded.archivePath,
              downloadRequired: false,
              downloadVerified: true,
              nativeDownloadId: downloaded.downloadId,
              downloadFinishedAt: new Date().toISOString(),
            });
          } catch (error) {
            const message = String(error.message || error);
            const cancelled = /cancel/i.test(message);
            updateJob(payload, nextDownload, cancelled ? "cancelled" : "failed", {
              error: `Native Vortex download stage failed: ${message}`,
              finishedAt: new Date().toISOString(),
            });
          }
          schedule(350);
          return;
        }
        // A malformed queued row without an archive and without a supported
        // exact-ID download source is not allowed to fall through to install.
        for (const job of payload.jobs) {
          if (["queued", "retry"].includes(normalizeStatus(job.status))
              && !String(job.archivePath || "").trim()) {
            updateJob(payload, job, "failed", {
              error: "No verified local archive or exact Nexus download is available after preflight.",
              finishedAt: new Date().toISOString(),
            });
          }
        }
        payload.downloadsPrepared = true;
        payload.phase = "installing";
        payload.downloadsPreparedAt = new Date().toISOString();
        writeJsonAtomic(queuePath, payload);
        schedule(150);
        return;
      }

      const next = payload.jobs.find((job) => ["queued", "retry"].includes(normalizeStatus(job.status)));
      if (!next) {
        const statuses = payload.jobs.map((job) => normalizeStatus(job.status));
        payload.finished = statuses.every((status) => TERMINAL.has(status));
        payload.finishedAt = new Date().toISOString();
        payload.updatedAt = payload.finishedAt;
        if (recoveredInterrupted) payload.recoveredInterruptedJobs = true;
        writeJsonAtomic(queuePath, payload);
        return;
      }

      let archivePath = String(next.archivePath || "").trim();
      const nativeDownloadId = next.nativeDownloadId || null;
      if (!archivePath) {
        updateJob(payload, next, "failed", {
          error: "Installation phase reached without a verified local archive.",
          finishedAt: new Date().toISOString(),
        });
        schedule(350);
        return;
      }
      archivePath = path.resolve(String(archivePath));
      try {
        const info = fs.lstatSync(archivePath);
        if (!info.isFile() || info.isSymbolicLink()) throw new Error("Archive is not a regular file.");
      } catch (_) {
        updateJob(payload, next, "failed", { error: `Archive file not found or unsafe: ${archivePath}` });
        schedule(350);
        return;
      }

      updateJob(payload, next, "installing", {
        startedAt: new Date().toISOString(),
        attempts: Number(next.attempts || 0) + 1,
        error: null,
      });

      // Register the archive through Vortex's normal Downloads manager, then
      // call its public start-install-download event. Unlike start-install,
      // this API accepts installerChoices, unattended, and profileId.
      let downloadId = null;
      let presetUsed = false;
      const requestedChoices = next.fomodArchiveInstallerMode === true && isValidFomodChoices(next.fomodChoices)
        ? next.fomodChoices
        : undefined;
      try {
        downloadId = await getOrImportDownload(api, archivePath, gameId, queueRoot, next.jobId);
      } catch (error) {
        updateJob(payload, next, "failed", {
          error: `Could not import archive into Vortex Downloads: ${String(error.message || error)}`,
          finishedAt: new Date().toISOString(),
        });
        schedule(350);
        return;
      }

      // Hashing and importing a large archive takes time. Do not start the install
      // if the user cancelled meanwhile.
      if (isCancelRequested(queuePath, payload)) {
        updateJob(payload, next, "cancelled", {
          error: "Cancelled by the Mod Manager Toolkit user.",
          downloadId,
          finishedAt: new Date().toISOString(),
        });
        schedule(350);
        return;
      }

      const installOptions = {
        profileId: typeof payload.targetProfileId === "string" && payload.targetProfileId.length > 0
          ? payload.targetProfileId
          : undefined,
        choices: requestedChoices,
        unattended: requestedChoices !== undefined,
      };
      presetUsed = requestedChoices !== undefined;
      if (next.fomodArchiveInstallerMode === true && !presetUsed) {
        next.fomodPresetFallback = String(next.fomodPresetUnavailableReason || "Saved FOMOD choices could not be verified; Vortex will show its native installer UI.");
      }
      updateJob(payload, next, "installing", {
        downloadId,
        nativeDownloadId,
        fomodPresetUsed: presetUsed,
        fomodPresetFallback: next.fomodPresetFallback || null,
      });

      await new Promise((resolve) => {
        let settled = false;
        const finish = (error, modId) => {
          if (settled) return;
          settled = true;
          try {
            const currentState = api.getState();
            const installedMods = currentState?.persistent?.mods?.[gameId] || {};
            const key = modId && installedMods[modId] ? String(modId) : "";
            if (error) {
              const message = String(error.message || error);
              const cancelled = /cancel|user.?abort/i.test(`${error.name || ""} ${message}`);
              updateJob(payload, next, cancelled ? "cancelled" : "failed", {
                error: message,
                downloadId,
                fomodPresetUsed: presetUsed,
                finishedAt: new Date().toISOString(),
              });
            } else if (key) {
              updateJob(payload, next, "completed", {
                downloadId,
                installedModId: key,
                installedModName: String(installedMods[key]?.attributes?.modName || next.modName || ""),
                fomodPresetUsed: presetUsed,
                finishedAt: new Date().toISOString(),
              });
            } else {
              updateJob(payload, next, "failed", {
                error: `Vortex reported installation success without a registered mod record (returned ID: ${String(modId || "none")}).`,
                downloadId,
                fomodPresetUsed: presetUsed,
                finishedAt: new Date().toISOString(),
              });
            }
          } catch (writeError) {
            // Avoid claiming success if the queue result cannot be persisted.
            api.showErrorNotification?.("Mod Manager Toolkit archive queue", writeError);
          }
          resolve();
        };

        try {
          api.events.emit("start-install-download", downloadId, installOptions, finish);
        } catch (error) {
          finish(error, undefined);
        }
      });

      schedule(350);
    } catch (error) {
      try {
        const payload = readJson(queuePath);
        if (payload && Array.isArray(payload.jobs)) {
          const job = payload.jobs.find((item) => normalizeStatus(item.status) === "installing");
          if (job) updateJob(payload, job, "failed", { error: String(error.message || error) });
        }
      } catch (_) {
        // The Toolkit will detect a malformed/stale queue and stop before
        // writing metadata. Never convert a queue I/O failure to success.
      }
      api.showErrorNotification?.("Mod Manager Toolkit archive queue failed", error);
    } finally {
      busy = false;
    }
  };

  api.events.on("gamemode-activated", (gameId) => {
    try {
      const payload = readJson(queuePath);
      if (payload && String(payload.targetGameId || "") === String(gameId || "")) schedule(250);
    } catch (_) {
      schedule(500);
    }
  });

  // Vortex loads this extension after scanning userData/plugins. Record an
  // acknowledgement immediately so the Bridge can distinguish a slow native
  // installer from an extension that did not load at all.
  try {
    const payload = readJson(queuePath);
    if (payload && payload.schema === 1 && payload.finished !== true) {
      payload.extensionLoadedAt = new Date().toISOString();
      payload.extensionVersion = "0.2.0";
      writeJsonAtomic(queuePath, payload);
    }
  } catch (error) {
    api.showErrorNotification?.("Mod Manager Toolkit could not read its archive queue", error);
  }
  schedule(2200);
  return true;
}

module.exports = init;
