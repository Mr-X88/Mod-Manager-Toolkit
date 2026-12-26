"use strict";
// Runs the shipped Vortex extension against in-memory stubs. Usage:
//   node vortex_archive_queue_cancel_harness.js <path to index.js>
// The scenarios need no Node API, so the same file also runs in a browser.

async function runCancelScenarios(source) {
  const QUEUE = "/ud/mvtb-archive-installer/queue.json";
  const CANCEL = "/ud/mvtb-archive-installer/cancel.json";
  const EXTENSION = "/ud/plugins/mvtb-archive-installer";

  function resolvePath(...parts) {
    let text = "";
    for (const part of parts) text = part.startsWith("/") ? part : `${text}/${part}`;
    const out = [];
    for (const piece of text.split("/")) {
      if (piece === "..") out.pop();
      else if (piece && piece !== ".") out.push(piece);
    }
    return `/${out.join("/")}`;
  }
  const path = {
    resolve: resolvePath, join: resolvePath,
    basename: (value) => value.split("/").pop(),
    dirname: (value) => value.slice(0, value.lastIndexOf("/")) || "/",
    isAbsolute: (value) => value.startsWith("/"),
  };

  async function scenario({ activeGame = "skyrimse", nexus = false, legacyFlag = false, cancelAt = null }) {
    const files = new Map([["/a.7z", "a"], ["/b.7z", "b"]]);
    const read = (name) => {
      if (!files.has(name)) throw Object.assign(new Error(`ENOENT ${name}`), { code: "ENOENT" });
      return files.get(name);
    };
    const stat = (name) => ({ isFile: () => true, isSymbolicLink: () => false, size: read(name).length });
    const fs = {
      readFileSync: read, writeFileSync: (name, data) => files.set(name, data), mkdirSync: () => {},
      renameSync: (from, to) => { files.set(to, read(from)); files.delete(from); },
      copyFileSync: (from, to) => files.set(to, read(from)),
      existsSync: (name) => files.has(name), unlinkSync: (name) => files.delete(name),
      lstatSync: stat, statSync: stat,
      createReadStream: () => ({ on(name, callback) { if (name === "end") setTimeout(callback, 0); return this; } }),
    };
    const crypto = { createHash: () => ({ update: () => {}, digest: () => "md5" }) };
    const modules = { fs, path, crypto };
    const jobs = nexus
      ? [{ jobId: "1", status: "queued", downloadRequired: true, nexusModId: 1, nexusFileId: 2, archivePath: null }]
      : ["/a.7z", "/b.7z"].map((archivePath, index) => ({ jobId: String(index + 1), status: "queued", archivePath }));
    files.set(QUEUE, JSON.stringify({
      schema: 1, targetGameId: "skyrimse", finished: false, jobs, ...(legacyFlag ? { cancelRequested: true } : {}),
    }));

    const events = [];
    const at = (name) => { events.push(name); if (name === cancelAt) files.set(CANCEL, "{}"); };
    const state = {
      settings: { gameMode: { current: activeGame } },
      persistent: { downloads: { files: {} }, mods: { skyrimse: {} } },
    };
    let installs = 0;
    const api = {
      getState: () => state,
      emitAndAwait: async () => { at("nexus-download"); return "pending"; },
      showErrorNotification: (_title, error) => events.push(`error: ${error}`),
      events: {
        on: () => {},
        emit: (name, ...args) => {
          if (name === "import-downloads") {
            at("import");
            const id = `download-${args[0][0]}`;
            state.persistent.downloads.files[id] = { id, state: "finished" };
            args[1]([id]);
          } else if (name === "start-install-download") {
            installs += 1;
            at("install");
            const id = `mod-${installs}`;
            state.persistent.mods.skyrimse[id] = { attributes: {} };
            setTimeout(() => args[2](null, id), 0);
          }
        },
      },
    };
    const moduleStub = { exports: {} };
    new Function("require", "module", "process", "__dirname", "setTimeout", source)(
      (name) => modules[name], moduleStub, { pid: 1 }, EXTENSION, (callback) => setTimeout(callback, 0),
    );
    if (cancelAt === "start") files.set(CANCEL, "{}");
    moduleStub.exports({ api });
    let queue;
    for (let tick = 0; tick < 200; tick += 1) {
      await new Promise((resolve) => setTimeout(resolve, 5));
      queue = JSON.parse(files.get(QUEUE));
      if (queue.finished) break;
    }
    return `${queue.jobs.map((job) => job.status).join(",")} finished=${queue.finished} installs=${installs}`
      + events.filter((item) => item.startsWith("error")).join(" ");
  }

  const expected = [
    ["no cancellation", {}, "completed,completed finished=true installs=2"],
    ["cancel during an install", { cancelAt: "install" }, "completed,cancelled finished=true installs=1"],
    ["cancel during the archive import", { cancelAt: "import" }, "cancelled,cancelled finished=true installs=0"],
    ["cancel during a Nexus download", { cancelAt: "nexus-download", nexus: true }, "cancelled finished=true installs=0"],
    ["cancel while another game is active", { cancelAt: "start", activeGame: "fallout4" }, "cancelled,cancelled finished=true installs=0"],
    ["flag inside queue.json", { legacyFlag: true }, "cancelled,cancelled finished=true installs=0"],
  ];
  const lines = [];
  for (const [name, options, want] of expected) {
    const got = await scenario(options);
    lines.push(`${got === want ? "PASS" : "FAIL"} ${name}: ${got}`);
  }
  return lines;
}

if (typeof module !== "undefined" && typeof require !== "undefined" && require.main === module) {
  runCancelScenarios(require("fs").readFileSync(process.argv[2], "utf8")).then((lines) => {
    console.log(lines.join("\n"));
    process.exit(lines.every((line) => line.startsWith("PASS")) ? 0 : 1);
  });
}
