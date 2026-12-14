#!/usr/bin/env python3

import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psutil
import requests

from app_runtime import data_dir


logging.basicConfig(level=logging.INFO, format="(%(asctime)s) %(message)s")
logger = logging.getLogger("vencord-auto-repair")

SCRIPT_VERSION = "0.4.2"
WINDOWS_INSTALLER_URL = "https://github.com/Vencord/Installer/releases/latest/download/VencordInstallerCli.exe"
LINUX_INSTALLER_URL = "https://github.com/Vencord/Installer/releases/latest/download/VencordInstallerCli-linux"
SETTINGS_FILENAME = "settings.json"
STATE_FILENAME = "state.json"
INSTALLER_FILENAME = "VencordInstallerCli.exe" if os.name == "nt" else "VencordInstallerCli-linux"
NOISETOGGLE_BRIDGE_BEGIN = "/* NoiseToggleBridge BEGIN */"
NOISETOGGLE_BRIDGE_END = "/* NoiseToggleBridge END */"
NOISETOGGLE_BRIDGE_VERSION = "/* NoiseToggleBridge VERSION 4 */"

NOISETOGGLE_VENCORD_PATCH_SOURCE = r'''
/* NoiseToggleBridge BEGIN */
/* NoiseToggleBridge VERSION 4 */
(() => {
    if (global.__NoiseToggleBridgeVersion === 4) return;
    global.__NoiseToggleBridgeVersion = 4;

    const crypto = require("crypto");
    const electron = require("electron");
    const fs = require("fs");
    const http = require("http");
    const path = require("path");
    const settingsPath = path.join(process.env.APPDATA, "NoiseToggle", "settings.json");
    const readSettings = () => JSON.parse(fs.readFileSync(settingsPath, "utf8"));

    const getDiscordWindow = () => {
        const windows = electron.BrowserWindow.getAllWindows().filter(window => !window.isDestroyed());
        return windows.find(window => {
            try {
                return /^https:\/\/(canary\.|ptb\.)?discord\.com\//i.test(window.webContents.getURL());
            } catch {
                return false;
            }
        }) || windows[0];
    };

    const rendererSource = mode => `(async requested => {
    const unwrap = module => [module, module?.default, module?.Z, module?.ZP]
        .filter((value, index, values) => value && values.indexOf(value) === index);

    const findModule = predicate => {
        const matchingExport = module => unwrap(module).find(candidate =>
            candidate[Symbol.toStringTag] !== "IntlMessagesProxy" && predicate(candidate));
        const vencord = globalThis.Vencord?.Webpack;
        const betterDiscord = globalThis.BdApi?.Webpack;
        for (const find of [
            vencord?.find?.bind(vencord),
            betterDiscord?.getModule?.bind(betterDiscord)
        ]) {
            try {
                const found = matchingExport(find?.(module => !!matchingExport(module)));
                if (found) return found;
            } catch {}
        }
        return null;
    };

    const wait = () => new Promise(resolve => setTimeout(resolve, 100));
    let store;
    let actions;
    for (let attempt = 0; attempt < 10; attempt++) {
        store = findModule(candidate =>
            typeof candidate.getNoiseCancellation === "function" &&
            typeof candidate.getNoiseSuppression === "function" &&
            (typeof candidate.getMediaEngine === "function" || typeof candidate.getInputDeviceId === "function"));
        actions = requested === null ? null : findModule(candidate =>
            typeof candidate.setNoiseCancellation === "function" &&
            typeof candidate.setNoiseSuppression === "function");
        if (store && (requested === null || actions)) break;
        await wait();
    }
    if (!store) throw new Error("Discord's noise suppression state is unavailable");

    const readMode = () => {
        const krisp = store.getNoiseCancellation();
        const standard = store.getNoiseSuppression();
        if (typeof krisp !== "boolean" || typeof standard !== "boolean") {
            throw new Error("Discord returned an unsupported noise suppression state");
        }
        return krisp ? "krisp" : standard ? "standard" : "none";
    };

    const report = mode => ({ ok: true, mode, krispEnabled: mode === "krisp", KrispEnabled: mode === "krisp" });
    const current = readMode();
    if (requested === null || current === requested) return report(current);
    if (!actions) throw new Error("Discord's noise suppression controls are unavailable");

    if (requested === "krisp") {
        await Promise.resolve(actions.setNoiseSuppression(false));
        await Promise.resolve(actions.setNoiseCancellation(true));
    } else {
        await Promise.resolve(actions.setNoiseCancellation(false));
        await Promise.resolve(actions.setNoiseSuppression(requested === "standard"));
    }

    for (let attempt = 0; attempt < 10; attempt++) {
        if (readMode() === requested) return report(requested);
        await wait();
    }
    throw new Error("Discord's live noise suppression mode did not match " + requested);
}    )(${JSON.stringify(mode)})`;

    const evalInDiscord = async mode => {
        const window = getDiscordWindow();
        if (!window) throw new Error("Discord window was not found");
        return await window.webContents.executeJavaScript(rendererSource(mode), true);
    };

    // Screen-share audio redirect (Wave Link). Runs in Discord's renderer.
    // Discord captures a whole-screen share with "every process except
    // Discord" (soundshare id 1). While NoiseToggle keeps a fresh target pid
    // registered, that capture is pointed at NoiseToggle's stream audio router
    // instead, which carries every application's own audio exactly once.
    // Window shares and an expired or missing target keep Discord's behavior.
    const streamAudioRenderer = async target => {
        const STALE_MS = 5000;
        const state = globalThis.__NoiseToggleStreamAudio ??= {
            pid: null, expires: 0, redirected: false, installed: false, streamStore: null
        };
        state.pid = Number.isInteger(target) && target > 1 ? target : null;
        state.expires = state.pid ? Date.now() + STALE_MS : 0;

        // Hook the media engine's setGoLiveSource: every go-live (and every
        // quality update of a running one) passes the screen-share audio
        // target through it as desktopDescription.soundshareId.
        const webpack = globalThis.Vencord?.Webpack;
        if (!state.installed && webpack?.find) {
            const mediaEngineStore = webpack.find(candidate =>
                typeof candidate?.getMediaEngine === "function" &&
                typeof candidate?.getGoLiveSource === "function");
            let owner = null;
            try {
                owner = mediaEngineStore?.getMediaEngine?.() ?? null;
            } catch {}
            while (owner && !Object.prototype.hasOwnProperty.call(owner, "setGoLiveSource")) {
                owner = Object.getPrototypeOf(owner);
            }
            if (owner && typeof owner.setGoLiveSource === "function") {
                if (!owner.setGoLiveSource.__noiseToggle) {
                    const original = owner.setGoLiveSource;
                    const patched = function (settings, ...rest) {
                        const current = globalThis.__NoiseToggleStreamAudio;
                        const description = settings?.desktopDescription;
                        if (current && description) {
                            const redirect = description.soundshareId === 1 &&
                                current.pid != null && Date.now() < current.expires;
                            current.redirected = redirect;
                            if (redirect) {
                                settings = {
                                    ...settings,
                                    desktopDescription: {
                                        ...description,
                                        soundshareId: current.pid,
                                        useLoopback: true
                                    }
                                };
                            }
                        } else if (current && settings == null) {
                            current.redirected = false;
                        }
                        return original.call(this, settings, ...rest);
                    };
                    patched.__noiseToggle = true;
                    owner.setGoLiveSource = patched;
                }
                state.installed = true;
            }
        }
        if (!state.streamStore && webpack?.find) {
            state.streamStore = webpack.find(candidate =>
                typeof candidate?.getCurrentUserActiveStream === "function") ?? null;
        }

        let streaming = false;
        try {
            streaming = state.streamStore?.getCurrentUserActiveStream?.() != null;
        } catch {}
        if (!streaming) state.redirected = false;
        return { ok: true, installed: state.installed, active: state.redirected && streaming };
    };

    const streamAudioInDiscord = async pid => {
        const window = getDiscordWindow();
        if (!window) throw new Error("Discord window was not found");
        return await window.webContents.executeJavaScript(
            `(${streamAudioRenderer.toString()})(${JSON.stringify(pid)})`, true);
    };
    const send = (res, status, payload) => {
        const body = JSON.stringify(payload);
        res.writeHead(status, {
            "Content-Type": "application/json",
            "Content-Length": Buffer.byteLength(body),
            "Cache-Control": "no-store"
        });
        res.end(body);
    };
    const loopback = req => ["127.0.0.1", "::1", "::ffff:127.0.0.1"].includes(req.socket?.remoteAddress);
    const sameToken = (actual, expected) => {
        const left = Buffer.from(actual || "");
        const right = Buffer.from(expected || "");
        return left.length === right.length && left.length > 0 && crypto.timingSafeEqual(left, right);
    };

    const start = () => {
        let settings;
        try {
            settings = readSettings();
        } catch (error) {
            console.error("[NoiseToggleBridge] Missing settings:", error);
            return;
        }

        const port = settings.BridgePort || settings.bridgePort || 28473;
        const token = settings.BridgeToken || settings.bridgeToken;
        const server = http.createServer((req, res) => {
            if (!loopback(req) || !sameToken(req.headers.authorization, `Bearer ${token}`)) {
                return send(res, 401, { error: "Unauthorized" });
            }
            if (req.method === "GET" && req.url === "/health") {
                return send(res, 200, { ok: true, bridgeVersion: 4 });
            }
            if (req.method === "GET" && req.url === "/state") {
                evalInDiscord(null)
                    .then(state => send(res, 200, state))
                    .catch(error => send(res, 500, { error: String(error?.message || error) }));
                return;
            }
            if (req.method === "POST" && ["/suppression", "/krisp"].includes(req.url)) {
                let body = "";
                req.on("data", chunk => {
                    body += chunk;
                    if (body.length > 64 * 1024) req.destroy();
                });
                req.on("end", () => {
                    try {
                        const request = JSON.parse(body || "{}");
                        const mode = req.url === "/krisp" && typeof request.enabled === "boolean"
                            ? (request.enabled ? "krisp" : "none")
                            : request.mode;
                        if (!["none", "standard", "krisp"].includes(mode)) {
                            return send(res, 400, { error: "Invalid noise suppression mode" });
                        }
                        evalInDiscord(mode)
                            .then(state => send(res, 200, state))
                            .catch(error => send(res, 500, { error: String(error?.message || error) }));
                    } catch (error) {
                        send(res, 400, { error: String(error?.message || error) });
                    }
                });
                return;
            }
            if (req.method === "POST" && req.url === "/stream-audio") {
                let body = "";
                req.on("data", chunk => {
                    body += chunk;
                    if (body.length > 64 * 1024) req.destroy();
                });
                req.on("end", () => {
                    try {
                        const request = JSON.parse(body || "{}");
                        const pid = request.pid ?? null;
                        if (pid !== null && !(Number.isInteger(pid) && pid > 1)) {
                            return send(res, 400, { error: "Invalid stream audio pid" });
                        }
                        streamAudioInDiscord(pid)
                            .then(state => send(res, 200, state))
                            .catch(error => send(res, 500, { error: String(error?.message || error) }));
                    } catch (error) {
                        send(res, 400, { error: String(error?.message || error) });
                    }
                });
                return;
            }
            send(res, 404, { error: "Not found" });
        });

        server.on("error", error => console.error("[NoiseToggleBridge] Server error:", error));
        server.listen(port, "127.0.0.1", () =>
            console.log(`[NoiseToggleBridge] v4 listening on 127.0.0.1:${port}`));
    };

    try {
        electron.app?.whenReady ? electron.app.whenReady().then(start) : start();
    } catch (error) {
        console.error("[NoiseToggleBridge] Startup failed:", error);
    }
})();
/* NoiseToggleBridge END */
'''

BRANCH_TO_FOLDER = {
    "stable": "Discord",
    "ptb": "DiscordPTB",
    "canary": "DiscordCanary",
}

BRANCH_TO_PROCESS = {
    "stable": "Discord.exe",
    "ptb": "DiscordPTB.exe",
    "canary": "DiscordCanary.exe",
}

LINUX_BRANCH_TO_COMMANDS = {
    "stable": ["discord", "Discord"],
    "ptb": ["discord-ptb", "discordptb", "DiscordPTB"],
    "canary": ["discord-canary", "discordcanary", "DiscordCanary"],
}

LINUX_BRANCH_TO_DIRS = {
    "stable": [
        "Discord",
        "discord",
        "com.discordapp.Discord",
    ],
    "ptb": [
        "DiscordPTB",
        "discordptb",
        "discord-ptb",
        "com.discordapp.DiscordPTB",
    ],
    "canary": [
        "DiscordCanary",
        "discordcanary",
        "discord-canary",
        "com.discordapp.DiscordCanary",
    ],
}

UPDATER_DONE_MESSAGES = (
    "Updater main thread exiting",
    "Already up to date. Nothing to do",
)


@dataclass
class DiscordInstall:
    branch: str
    root_path: Path
    executable_hint: Optional[Path] = None

    @property
    def process_name(self) -> str:
        if os.name == "nt":
            return BRANCH_TO_PROCESS[self.branch]
        return LINUX_BRANCH_TO_COMMANDS[self.branch][0]

    @property
    def updater_log_path(self) -> Path:
        appdata = Path(os.environ["APPDATA"])
        return appdata / self.process_name.removesuffix(".exe").lower() / "logs" / f"{self.process_name.removesuffix('.exe')}_updater_rCURRENT.log"

    @property
    def update_exe(self) -> Path:
        return self.root_path / "Update.exe"

    def latest_app_dir(self) -> Optional[Path]:
        if os.name != "nt":
            return None

        app_dirs = []
        for child in self.root_path.iterdir():
            if child.is_dir() and child.name.startswith("app-"):
                app_dirs.append(child)

        if not app_dirs:
            return None

        app_dirs.sort(key=lambda item: version_key(item.name.removeprefix("app-")))
        return app_dirs[-1]

    def latest_version(self) -> Optional[str]:
        if os.name != "nt":
            return self.install_signature()

        app_dir = self.latest_app_dir()
        return None if app_dir is None else app_dir.name

    def resources_dir(self) -> Optional[Path]:
        if os.name != "nt":
            resources = self.root_path / "resources"
            if resources.exists():
                return resources
            if (self.root_path / "app.asar").exists():
                return self.root_path
            return None

        app_dir = self.latest_app_dir()
        if app_dir is None:
            return None
        return app_dir / "resources"

    def app_asar_path(self) -> Optional[Path]:
        resources = self.resources_dir()
        if resources is None:
            return None
        path = resources / "app.asar"
        return path if path.exists() else None

    def backup_asar_path(self) -> Optional[Path]:
        resources = self.resources_dir()
        if resources is None:
            return None
        for candidate in ("_app.asar", "_app.asar.unpacked"):
            path = resources / candidate
            if path.exists():
                return path
        return None

    def is_vencord_patched(self) -> bool:
        return self.app_asar_path() is not None and self.backup_asar_path() is not None

    def has_plain_app_asar(self) -> bool:
        return self.app_asar_path() is not None and self.backup_asar_path() is None

    def install_signature(self) -> Optional[str]:
        app_asar = self.app_asar_path()
        if app_asar is None:
            return None
        stat = app_asar.stat()
        return f"{app_asar}:{stat.st_size}:{int(stat.st_mtime)}"


def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def settings_path() -> Path:
    return data_dir() / SETTINGS_FILENAME


def state_path() -> Path:
    return data_dir() / STATE_FILENAME


def installer_path() -> Path:
    return data_dir() / "downloads" / INSTALLER_FILENAME


def version_key(version: str) -> tuple[int, ...]:
    parts = version.split(".")
    parsed = []
    for part in parts:
        digits = "".join(ch for ch in part if ch.isdigit())
        parsed.append(int(digits or "0"))
    return tuple(parsed)


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default.copy()

    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    return {**default, **data}


def save_json(path: Path, data: dict) -> None:
    from app_runtime import atomic_write_json
    atomic_write_json(path, data)


def noise_toggle_settings_path() -> Path:
    if os.name != "nt":
        return Path.home() / ".config" / "NoiseToggle" / "settings.json"
    return Path(os.environ["APPDATA"]) / "NoiseToggle" / "settings.json"


def vencord_patcher_path() -> Optional[Path]:
    if os.name != "nt":
        return None
    return Path(os.environ["APPDATA"]) / "Vencord" / "dist" / "patcher.js"


def noise_toggle_bridge_available() -> bool:
    return noise_toggle_settings_path().exists()


def is_noise_toggle_bridge_installed() -> bool:
    patcher = vencord_patcher_path()
    if patcher is None or not patcher.exists():
        return False

    try:
        content = patcher.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False

    expected = NOISETOGGLE_VENCORD_PATCH_SOURCE.strip().replace("\r\n", "\n")
    normalized = content.replace("\r\n", "\n")
    if normalized.count(NOISETOGGLE_BRIDGE_BEGIN) != 1 or normalized.count(NOISETOGGLE_BRIDGE_END) != 1:
        return False

    begin = normalized.index(NOISETOGGLE_BRIDGE_BEGIN)
    end = normalized.index(NOISETOGGLE_BRIDGE_END, begin) + len(NOISETOGGLE_BRIDGE_END)
    return normalized[begin:end].strip() == expected


def remove_noise_toggle_bridge_blocks(content: str) -> str:
    updated = content
    while NOISETOGGLE_BRIDGE_BEGIN in updated:
        begin = updated.index(NOISETOGGLE_BRIDGE_BEGIN)
        end = updated.find(NOISETOGGLE_BRIDGE_END, begin + len(NOISETOGGLE_BRIDGE_BEGIN))
        if end < 0:
            updated = updated[:begin]
            break
        updated = updated[:begin] + updated[end + len(NOISETOGGLE_BRIDGE_END):]
    return updated


def install_noise_toggle_bridge(dry_run: bool = False) -> bool:
    if os.name != "nt":
        logger.info("NoiseToggle bridge auto-repair is Windows-only; skipping")
        return False

    settings = noise_toggle_settings_path()
    if not settings.exists():
        logger.info("NoiseToggle settings not found at %s; skipping NoiseToggle bridge repair", settings)
        return False

    patcher = vencord_patcher_path()
    if patcher is None or not patcher.exists():
        logger.info("Vencord patcher not found; skipping NoiseToggle bridge repair")
        return False

    content = patcher.read_text(encoding="utf-8", errors="replace")
    clean = remove_noise_toggle_bridge_blocks(content).rstrip()
    updated = clean + "\n\n" + NOISETOGGLE_VENCORD_PATCH_SOURCE.strip() + "\n"

    if updated == content:
        logger.info("NoiseToggle Vencord bridge already installed")
        return False

    if dry_run:
        logger.info("Dry run: would install NoiseToggle Vencord bridge into %s", patcher)
        return False

    backup = patcher.with_suffix(patcher.suffix + ".noisetoggle.bak")
    if not backup.exists():
        backup.write_text(clean + "\n", encoding="utf-8")

    patcher.write_text(updated, encoding="utf-8")
    logger.info("Installed NoiseToggle Vencord bridge into %s", patcher)
    return True


def default_settings() -> dict:
    return {
        "installer_path": str(installer_path()),
        "download_installer_if_missing": True,
        "restart_discord_after_repair": True,
        "restart_discord_after_install": True,
        "repair_noise_toggle_bridge": True,
        "restart_discord_after_noise_toggle_bridge": True,
        "watched_branches": ["stable", "ptb", "canary"],
    }


def discover_installs() -> list[DiscordInstall]:
    if os.name == "nt":
        return discover_windows_installs()
    return discover_linux_installs()


def discover_windows_installs() -> list[DiscordInstall]:
    localappdata = Path(os.environ["LOCALAPPDATA"])
    installs = []

    for branch, folder_name in BRANCH_TO_FOLDER.items():
        root = localappdata / folder_name
        if root.exists():
            installs.append(DiscordInstall(branch=branch, root_path=root))

    return installs


def discover_linux_installs() -> list[DiscordInstall]:
    home = Path.home()
    search_roots = [
        Path("/usr/share"),
        Path("/usr/lib64"),
        Path("/opt"),
        home / ".local/share",
        home / ".dvm",
        Path("/var/lib/flatpak/app"),
        home / ".local/share/flatpak/app",
    ]

    installs = []
    seen = set()
    for branch, dir_names in LINUX_BRANCH_TO_DIRS.items():
        for root in search_roots:
            for dir_name in dir_names:
                candidate = root / dir_name
                resolved = resolve_linux_discord_root(candidate)
                if resolved is None:
                    continue

                key = str(resolved)
                if key in seen:
                    continue
                seen.add(key)
                installs.append(
                    DiscordInstall(
                        branch=branch,
                        root_path=resolved,
                        executable_hint=find_linux_executable(branch, resolved),
                    )
                )
    return installs


def resolve_linux_discord_root(candidate: Path) -> Optional[Path]:
    if not candidate.exists():
        return None

    flatpak_prefix = "com.discordapp."
    if candidate.name.startswith(flatpak_prefix) and "current" not in candidate.parts:
        suffix = candidate.name[len(flatpak_prefix):]
        mapped = {
            "Discord": "discord",
            "DiscordPTB": "discord-ptb",
            "DiscordCanary": "discord-canary",
        }.get(suffix, suffix.lower())
        candidate = candidate / "current" / "active" / "files" / mapped

    resources = candidate / "resources"
    if resources.exists() or (candidate / "app.asar").exists():
        return candidate
    return None


def find_linux_executable(branch: str, root_path: Path) -> Optional[Path]:
    candidates = [
        root_path / "Discord",
        root_path / "discord",
        root_path.parent / "bin" / LINUX_BRANCH_TO_COMMANDS[branch][0],
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def get_processes_by_name(process_name: str) -> list[psutil.Process]:
    matches = []
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            if proc.info["name"] == process_name:
                matches.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return matches


def get_processes_for_install(install: DiscordInstall) -> list[psutil.Process]:
    if os.name == "nt":
        return get_processes_by_name(install.process_name)

    names = set(LINUX_BRANCH_TO_COMMANDS[install.branch])
    matches = []
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            name = proc.info.get("name") or ""
            exe = Path(proc.info.get("exe") or "").name
            cmdline = " ".join(proc.info.get("cmdline") or [])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

        if name in names or exe in names or any(token in cmdline for token in names):
            matches.append(proc)
    return matches


def is_running(install: DiscordInstall) -> bool:
    return bool(get_processes_for_install(install))


def is_update_exe_running(install: DiscordInstall) -> bool:
    if os.name != "nt":
        return False

    update_exe = str(install.update_exe).lower()
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            exe = (proc.info.get("exe") or "").lower()
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

        if exe == update_exe or update_exe in cmdline:
            return True
    return False


def clear_updater_log(log_path: Path) -> None:
    if os.name != "nt":
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("", encoding="utf-8")


def start_discord(install: DiscordInstall) -> None:
    if os.name == "nt":
        if not install.update_exe.exists():
            raise FileNotFoundError(f"Update.exe not found at {install.update_exe}")

        command = [str(install.update_exe), "--processStart", install.process_name]
        logger.info("Starting %s via Update.exe", install.branch)
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW)
        return

    executable = install.executable_hint
    if executable is None or not executable.exists():
        for candidate in LINUX_BRANCH_TO_COMMANDS[install.branch]:
            resolved = shutil.which(candidate)
            if resolved:
                executable = Path(resolved)
                break

    if executable is None:
        raise FileNotFoundError(f"Could not find a Discord executable for {install.branch}")

    logger.info("Starting %s via %s", install.branch, executable)
    subprocess.Popen([str(executable)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def kill_discord(install: DiscordInstall) -> None:
    for proc in get_processes_for_install(install):
        try:
            logger.info("Killing %s (PID %s)", proc.name(), proc.pid)
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    deadline = time.time() + 15
    while time.time() < deadline and is_running(install):
        time.sleep(0.25)
    if is_running(install):
        raise PermissionError(f"Could not stop {install.branch}; repair deferred")


def updater_log_signals_done(log_path: Path) -> bool:
    if os.name != "nt":
        return True
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return False

    return any(message in content for message in UPDATER_DONE_MESSAGES)


def wait_for_update_completion(install: DiscordInstall, timeout_seconds: int = 120) -> None:
    logger.info("Waiting for Discord updater to settle for %s", install.branch)
    deadline = time.time() + timeout_seconds
    seen_update_activity = False
    last_version = install.latest_version()
    stable_checks = 0

    while time.time() < deadline:
        current_version = install.latest_version()
        if current_version != last_version:
            seen_update_activity = True
            last_version = current_version
            stable_checks = 0

        updater_running = is_update_exe_running(install)
        log_done = updater_log_signals_done(install.updater_log_path)

        if updater_running:
            seen_update_activity = True

        if not updater_running and (log_done or seen_update_activity):
            stable_checks += 1
            if stable_checks >= 4:
                return
        else:
            stable_checks = 0

        time.sleep(0.5)

    raise TimeoutError(f"Discord updater did not settle for {install.branch}; repair deferred")


def download_installer(target: Path) -> None:
    logger.info("Downloading official Vencord installer CLI")
    installer_url = WINDOWS_INSTALLER_URL if os.name == "nt" else LINUX_INSTALLER_URL
    response = requests.get(installer_url, timeout=60)
    response.raise_for_status()
    temporary = target.with_suffix(target.suffix + ".download")
    try:
        temporary.write_bytes(response.content)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    if os.name != "nt":
        target.chmod(0o755)


def ensure_installer(settings: dict) -> Path:
    configured = Path(settings["installer_path"]).expanduser()
    if configured.exists():
        return configured

    if not settings.get("download_installer_if_missing", True):
        raise FileNotFoundError(f"Vencord installer not found at {configured}")

    configured.parent.mkdir(parents=True, exist_ok=True)
    download_installer(configured)
    return configured


def run_vencord_repair(installer: Path, install: DiscordInstall) -> None:
    logger.info("Repairing Vencord for %s using official installer", install.branch)
    command = [
        str(installer),
        "--repair",
        "--location",
        str(install.root_path),
    ]
    result = subprocess.run(command, check=False, timeout=180,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    logger.info("Vencord installer: %s", result.stdout.decode(errors="replace")[-16000:])
    if result.returncode != 0:
        raise RuntimeError(f"Vencord installer exited with code {result.returncode} for {install.branch}")


def run_vencord_install(installer: Path, install: DiscordInstall) -> None:
    logger.info("Installing Vencord for %s using official installer", install.branch)
    command = [
        str(installer),
        "--install",
        "--location",
        str(install.root_path),
    ]
    result = subprocess.run(command, check=False, timeout=180,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    logger.info("Vencord installer: %s", result.stdout.decode(errors="replace")[-16000:])
    if result.returncode != 0:
        raise RuntimeError(f"Vencord installer exited with code {result.returncode} for {install.branch}")


def maybe_prepare_update(install: DiscordInstall) -> None:
    if is_update_exe_running(install):
        wait_for_update_completion(install)
    elif is_running(install):
        logger.info("%s is running without updater activity; leaving it alone until repair is needed", install.branch)
    else:
        logger.info("%s is not running and updater is idle; skipping forced launch", install.branch)


def load_state() -> dict:
    return load_json(
        state_path(),
        {
            "last_seen_versions": {},
            "last_action": {},
        },
    )


def process_install(install: DiscordInstall, settings: dict, state: dict, force: bool, dry_run: bool) -> bool:
    logger.info("")
    logger.info("Processing %s at %s", install.branch, install.root_path)

    maybe_prepare_update(install)

    current_version = install.latest_version()
    if current_version is None:
        logger.warning("No app-* directory found for %s", install.branch)
        return False

    last_seen_version = state["last_seen_versions"].get(install.branch)
    last_action = state["last_action"].get(install.branch)
    has_seen_branch_before = last_seen_version is not None or last_action is not None
    version_changed = current_version != last_seen_version
    vencord_patched = install.is_vencord_patched()
    patch_missing = not vencord_patched
    plain_discord = install.has_plain_app_asar()

    if last_action == "installed":
        desired_action = "repair"
    elif force:
        desired_action = "install" if plain_discord else "repair"
    elif not patch_missing:
        desired_action = None
    elif has_seen_branch_before and version_changed and plain_discord:
        desired_action = "repair"
    elif plain_discord:
        desired_action = "install"
    else:
        desired_action = "repair"

    logger.info("Current version: %s | Last seen: %s", current_version, last_seen_version)
    logger.info("Vencord patched: %s", "yes" if not patch_missing else "no")
    logger.info("Planned action: %s", desired_action or "none")

    if desired_action is None:
        if settings.get("repair_noise_toggle_bridge", True) and noise_toggle_bridge_available() and not is_noise_toggle_bridge_installed():
            logger.info("Vencord is healthy, but NoiseToggle bridge is missing")
            if dry_run:
                install_noise_toggle_bridge(dry_run=True)
                return False

            bridge_changed = install_noise_toggle_bridge()
            if bridge_changed and settings.get("restart_discord_after_noise_toggle_bridge", True) and is_running(install):
                kill_discord(install)
                start_discord(install)
            state["last_seen_versions"][install.branch] = current_version
            state["last_action"][install.branch] = "bridge-repaired"
            return bridge_changed

        state["last_seen_versions"][install.branch] = current_version
        logger.info("No action needed for %s", install.branch)
        return False

    if dry_run:
        logger.info("Dry run: would %s %s now", desired_action, install.branch)
        return False

    installer = ensure_installer(settings)
    # Downloading can take long enough for a new update to begin.
    if is_update_exe_running(install):
        wait_for_update_completion(install)
    was_running = is_running(install)
    kill_discord(install)

    if desired_action == "install":
        run_vencord_install(installer, install)
    else:
        run_vencord_repair(installer, install)

    if not install.is_vencord_patched():
        raise RuntimeError(f"{desired_action.title()} finished but Vencord does not appear patched for {install.branch}")

    bridge_changed = False
    if settings.get("repair_noise_toggle_bridge", True):
        bridge_changed = install_noise_toggle_bridge()

    state["last_seen_versions"][install.branch] = current_version
    state["last_action"][install.branch] = desired_action

    should_restart = (
        desired_action == "repair" and settings.get("restart_discord_after_repair", True)
    ) or (
        desired_action == "install" and settings.get("restart_discord_after_install", True)
    ) or (
        bridge_changed and settings.get("restart_discord_after_noise_toggle_bridge", True)
    )

    if should_restart and was_running:
        start_discord(install)

    logger.info("%s completed for %s", desired_action.title(), install.branch)
    return True


def main() -> int:
    logger.info("VencordAutoRepair v%s", SCRIPT_VERSION)
    force = "--force" in sys.argv
    dry_run = "--dry-run" in sys.argv
    if "--startup" in sys.argv:
        # Gives delayed Discord auto-starts time to begin their update.
        time.sleep(30)

    settings = load_json(settings_path(), default_settings())
    state = load_state()
    if not settings_path().exists():
        save_json(settings_path(), settings)
    save_json(state_path(), state)

    installs = discover_installs()
    watched = set(settings.get("watched_branches", []))
    installs = [install for install in installs if install.branch in watched]

    if not installs:
        logger.error("No Discord installs found in LOCALAPPDATA")
        return 1

    changed = False
    failed = False
    for install in installs:
        try:
            changed = process_install(install, settings, state, force, dry_run) or changed
            save_json(state_path(), state)
        except Exception:
            logger.exception("Failed processing %s", install.branch)
            failed = True

    save_json(state_path(), state)

    logger.info("")
    if failed:
        logger.error("Check finished with branch failures; see preceding diagnostics")
    elif dry_run:
        logger.info("Dry run complete; Discord files and processes were not changed")
    else:
        logger.info("Done%s", " with repairs applied" if changed else "; everything was already current")
    return 1 if failed else 0


if __name__ == "__main__":
    # Keep the legacy command-line entry point under the same lock and logging.
    from app import main as application_main
    raise SystemExit(application_main(["--run-once", *sys.argv[1:]]))
