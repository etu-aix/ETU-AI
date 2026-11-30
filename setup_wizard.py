"""
Orchestrateur du Setup Wizard pour ETU-AI.
Gère l'accueil, la sélection des modèles, le téléchargement, la préparation de MAIA-Beacon
et le démarrage supervisé du serveur d'IA sur le port configuré avec retour d'état en direct.
"""

from collections.abc import Callable
from collections import deque
import errno
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import platform
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Optional
import urllib.error
import urllib.request

from beacon_address import beacon_url, beacon_port
from storage.db import StorageManager
from storage.state_manager import state_manager
from setup_utils import atomic_json, file_lock

ROOT_DIR = Path(__file__).resolve().parent
AI_SERVER_DIR = ROOT_DIR / "ai-server"


def probe_beacon_port(port: int, http_timeout: float = 2) -> dict[str, Any]:
    """Inspect a loopback port without relying on a TCP connect to detect free ports."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
    except OSError as exc:
        probe.close()
        if exc.errno in {errno.EADDRINUSE, 10048}:  # WSAEADDRINUSE
            pass
        else:
            return {"port": port, "state": "unknown"}
    else:
        probe.close()
        return {"port": port, "state": "free"}
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/status")
        with urllib.request.urlopen(request, timeout=http_timeout) as response:
            status = json.loads(response.read(65537).decode("utf-8"))
        if isinstance(status, dict) and status.get("type") == "beacon" and isinstance(status.get("status"), str) and "active_model" in status:
            return {"port": port, "state": "beacon", "active_model": status.get("active_model")}
    except (OSError, ValueError, UnicodeError):
        pass
    return {"port": port, "state": "occupied"}


def discover_beacon_ports(exclude_port: Optional[int] = None) -> list[dict[str, Any]]:
    """Find Beacon APIs on local TCP listeners, including non-default ports."""
    ports: set[int] = set()
    if platform.system() == "Windows":
        try:
            result = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=3, check=False,
            )
            for line in (result.stdout or "").splitlines():
                fields = line.split()
                if len(fields) >= 4 and fields[0].upper() == "TCP" and fields[3].upper() == "LISTENING":
                    endpoint = fields[1].rsplit(":", 1)
                    if len(endpoint) == 2 and endpoint[1].isdigit():
                        ports.add(int(endpoint[1]))
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
            try:
                for line in table.read_text(encoding="ascii").splitlines()[1:]:
                    fields = line.split()
                    if len(fields) > 3 and fields[3] == "0A":
                        ports.add(int(fields[1].rsplit(":", 1)[1], 16))
            except OSError:
                continue
    if not ports:
        try:
            import psutil
            ports = {
                connection.laddr.port
                for connection in psutil.net_connections(kind="tcp")
                if connection.status == psutil.CONN_LISTEN and connection.laddr
            }
        except (ImportError, OSError):
            return []
    if exclude_port is not None:
        ports.discard(exclude_port)
    found: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(probe_beacon_port, port, 0.5): port for port in ports}
        for future in as_completed(futures):
            try:
                result = future.result()
            except Exception:
                continue
            if result["state"] == "beacon":
                found.append(result)
    return sorted(found, key=lambda item: item["port"])


class SetupWizardManager:
    """Gère l'état global et l'exécution du processus d'installation initiale."""

    def __init__(self, storage: Optional[StorageManager] = None):
        self.storage = storage or StorageManager()
        self.state_mgr = state_manager
        self.lock = threading.Lock()
        self.status = "idle"  # idle, running, completed, error
        self.current_step_index = 0
        self.steps = [
            {"id": "llama", "title": "Diagnostic et moteur d'inférence (llama-server)", "status": "pending"},
            {"id": "beacon", "title": "Environnement superviseur (MAIA-Beacon)", "status": "pending"},
            {"id": "models", "title": "Téléchargement du ou des modèles sélectionnés", "status": "pending"},
            {"id": "service", "title": "Démarrage et validation de l'inférence", "status": "pending"},
        ]
        self.progress_percent = 0.0
        self.setup_started_at: Optional[float] = None
        self.progress_samples: deque[tuple[float, float]] = deque(maxlen=120)
        self.logs: list[str] = []
        self.error_message: Optional[str] = None
        self.beacon_process: Optional[subprocess.Popen] = None
        self.setup_process: Optional[subprocess.Popen] = None
        self.cancel_event = threading.Event()
        self.active_downloader = None
        self.active_download_id: Optional[str] = None

    def cancel_setup(self) -> bool:
        """Request cancellation and stop work started by this setup run."""
        with self.lock:
            if self.status != "running":
                return False
            self.cancel_event.set()
            setup_process = self.setup_process
            beacon_process = self.beacon_process
            downloader = self.active_downloader
            download_id = self.active_download_id
        if downloader and download_id:
            downloader.cancel_download(download_id)
        seen_pids: set[int] = set()
        for process in (setup_process, beacon_process):
            if not process or process.pid in seen_pids:
                continue
            seen_pids.add(process.pid)
            if process and process.poll() is None:
                try:
                    if platform.system() == "Windows":
                        result = subprocess.run(
                            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                            capture_output=True, text=True, timeout=10,
                        )
                        if result.returncode and process.poll() is None:
                            process.kill()
                    else:
                        process.terminate()
                except (OSError, subprocess.SubprocessError) as exc:
                    self.add_log(f"[i] Arrêt du processus d'installation en cours : {exc}")
                    try:
                        process.kill()
                    except OSError:
                        pass
        return True

    def _start_tracked_process(self, command: list[str], **kwargs: Any) -> subprocess.Popen:
        """Start a child process while making it visible to cancellation atomically."""
        with self.lock:
            self._check_cancelled()
            process = subprocess.Popen(command, **kwargs)
            self.setup_process = process
        return process

    def _check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise InterruptedError("Installation annulée")

    def is_completed(self) -> bool:
        """Vérifie si l'installation a déjà été effectuée avec succès."""
        # 1. Vérification dans l'état persistant StateManager
        if self.state_mgr.is_setup_completed():
            return True
        # 2. Vérification dans SQLite settings
        val = self.storage.get_setting("setup_completed", "false")
        if val in ("true", True, "1"):
            return True
        return False

    def is_deferred(self) -> bool:
        """Indique que l'utilisateur a choisi de configurer le moteur plus tard."""
        return self.storage.get_setting("setup_deferred", "false") in ("true", True, "1")

    def is_beacon_enabled(self) -> bool:
        """Return the persisted user preference; existing installations stay enabled by default."""
        return self.storage.get_setting("beacon_enabled", True) is not False

    def is_external_beacon(self) -> bool:
        """An attached Beacon is owned by another application."""
        return self.storage.get_setting("beacon_external", False) is True

    def is_beacon_online(self) -> bool:
        """Only treat a recognizable Beacon as the service we control."""
        return probe_beacon_port(beacon_port())["state"] == "beacon"

    def is_model_ready(self, filename: str) -> bool:
        """Attend l'état réellement chargé, pas seulement l'ouverture du port."""
        try:
            with urllib.request.urlopen(f"{beacon_url()}/api/status", timeout=3) as resp:
                status = json.loads(resp.read().decode("utf-8"))
            return status.get("status") == "running" and self._model_names_match(status.get("active_model"), filename)
        except Exception:
            return False

    @staticmethod
    def _model_names_match(active_model: Any, filename: str) -> bool:
        """Compare Beacon model identifiers whether they include a path or extension."""
        if not isinstance(active_model, str) or not active_model.strip():
            return False
        active_name = Path(active_model.replace("\\", "/")).name
        expected_name = Path(filename.replace("\\", "/")).name
        return Path(active_name).stem.casefold() == Path(expected_name).stem.casefold()

    def ensure_beacon_running(self) -> bool:
        """Démarre le service MAIA-Beacon en arrière-plan s'il n'est pas déjà actif."""
        if not self.is_beacon_enabled():
            return False
        if self.is_beacon_online():
            return True
        if self.is_external_beacon():
            self.add_log("[!] Le Beacon externe ne répond pas sur le port configuré.")
            return False

        deadline = time.monotonic() + 300
        launch_lock = AI_SERVER_DIR / ".beacon-launch.lock"
        try:
            # Multiple ETU-AI instances (for example during a restart) can each
            # run their own recovery loop. Serialize only the launch window,
            # then wait for the owner to expose the API instead of starting a
            # second Beacon that will fail on .venv.maia.lock.
            with file_lock(launch_lock):
                if not self.is_beacon_enabled():
                    return False
                if self.is_beacon_online():
                    return True
                with self.lock:
                    if self.beacon_process and self.beacon_process.poll() is None:
                        process = self.beacon_process
                    else:
                        env = os.environ.copy()
                        env["PYTHONPATH"] = str(AI_SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")
                        cmd_run = [sys.executable, "beacon.py"]
                        process = subprocess.Popen(
                            cmd_run,
                            cwd=str(AI_SERVER_DIR),
                            env=env,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            bufsize=1,
                        )
                        self.beacon_process = process

                        def _stream(proc=process):
                            if proc.stdout:
                                for line in proc.stdout:
                                    message = line.rstrip()
                                    if message:
                                        self.add_log(f"[Beacon] {message}")

                        threading.Thread(target=_stream, daemon=True).start()

                while time.monotonic() < deadline:
                    if self.is_beacon_online():
                        return True
                    if process.poll() is not None:
                        self.add_log(f"[!] Beacon s'est arrêté avant d'ouvrir son API (code {process.returncode})")
                        return False
                    time.sleep(0.5)
                self.add_log("[!] Délai dépassé en attendant l'API MAIA-Beacon")
                return False
        except RuntimeError as exc:
            if "Another instance owns" not in str(exc):
                self.add_log(f"[!] Échec démarrage Beacon en arrière-plan: {exc}")
                return False
            self.add_log("[i] Un autre superviseur démarre déjà MAIA-Beacon ; attente de son API")
            while time.monotonic() < deadline:
                if self.is_beacon_online():
                    return True
                time.sleep(0.5)
            self.add_log("[!] Le superviseur concurrent n'a pas ouvert l'API MAIA-Beacon")
            return False

    def stop_beacon_listener(self, timeout: float = 15) -> bool:
        """Stop the managed Beacon; attached external instances remain untouched."""
        if self.is_external_beacon():
            return True
        if not self.is_beacon_online():
            # A supervisor can hold the setup lock while probing runtimes even
            # before it opens its configured port. Stop the process tree we launched so
            # restarts don't leave a hidden lock owner behind.
            process = self.beacon_process
            pids = set(self._beacon_supervisor_pids())
            if process and process.poll() is None:
                pids.add(process.pid)
            for pid in sorted(pids):
                if platform.system() == "Windows":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True, text=True, timeout=timeout,
                    )
                elif process and pid == process.pid:
                    process.terminate()
                else:
                    os.kill(pid, signal.SIGTERM)
            if process and process.poll() is None:
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            return True

        # Unload the active model first so llama-server can exit cleanly.
        stop_request = urllib.request.Request(
            f"{beacon_url()}/api/stop",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(stop_request, timeout=timeout):
                pass
        except (urllib.error.URLError, OSError):
            # A Beacon build may not expose /api/stop; the owning process is still stopped below.
            pass

        pids = self._beacon_listener_pids()
        if not pids:
            raise RuntimeError("Impossible de trouver le processus qui écoute sur le port de MAIA-Beacon")
        for pid in pids:
            if pid == os.getpid():
                raise RuntimeError("Le port de MAIA-Beacon est occupé par le serveur ETU-AI")
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            except OSError as exc:
                raise RuntimeError(f"Impossible d’arrêter MAIA-Beacon (PID {pid}) : {exc}") from exc

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.is_beacon_online():
            time.sleep(0.25)
        if self.is_beacon_online():
            raise RuntimeError("MAIA-Beacon ne s’est pas arrêté après la demande d’arrêt")
        return True

    def _beacon_listener_pids(self) -> list[int]:
        """Return process IDs listening on Beacon's fixed local API port."""
        try:
            import psutil

            return sorted({
                connection.pid
                for connection in psutil.net_connections(kind="inet")
                if connection.pid and connection.status == psutil.CONN_LISTEN
                and connection.laddr and connection.laddr.port == beacon_port()
            })
        except Exception:
            pass

        if platform.system() == "Windows":
            try:
                result = subprocess.run(
                    ["netstat", "-ano", "-p", "tcp"], capture_output=True,
                    timeout=10, check=True,
                )
                pids = set()
                output = result.stdout or b""
                if isinstance(output, bytes):
                    output = output.decode(sys.getfilesystemencoding(), errors="replace")
                for line in output.splitlines():
                    fields = line.split()
                    if len(fields) >= 5 and fields[0].upper() == "TCP" and fields[3].upper() == "LISTENING":
                        if fields[1].rsplit(":", 1)[-1] == str(beacon_port()) and fields[4].isdigit():
                            pids.add(int(fields[4]))
                return sorted(pids)
            except (OSError, subprocess.SubprocessError):
                return []

        for command in (["lsof", f"-tiTCP:{beacon_port()}", "-sTCP:LISTEN"], ["fuser", "-n", "tcp", str(beacon_port())]):
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=10)
                pids = {int(token) for token in f"{result.stdout} {result.stderr}".split() if token.isdigit()}
                if pids:
                    return sorted(pids)
            except (OSError, subprocess.SubprocessError, ValueError):
                continue
        return []

    @staticmethod
    def _beacon_supervisor_pids() -> list[int]:
        """Find only Beacon supervisors started from this ETU-AI checkout."""
        try:
            import psutil

            expected_cwd = str(AI_SERVER_DIR.resolve()).casefold()
            expected_script = str((AI_SERVER_DIR / "beacon.py").resolve()).casefold()
            matches = []
            for process in psutil.process_iter(["pid", "cmdline", "cwd"]):
                try:
                    argv = [str(part).casefold() for part in (process.info.get("cmdline") or [])]
                    cwd = str(process.info.get("cwd") or "").casefold()
                    if "beacon.py" in argv and (cwd == expected_cwd or expected_script in argv):
                        matches.append(int(process.info["pid"]))
                except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
                    continue
            return sorted(set(matches))
        except Exception:
            return []

    def get_status(self) -> dict[str, Any]:
        """Retourne l'état complet du setup pour le frontend."""
        with self.lock:
            return {
                "completed": self.is_completed(),
                "deferred": self.is_deferred(),
                "beacon_online": self.is_beacon_online(),
                "status": self.status,
                "current_step": self.current_step_index,
                "steps": self.steps,
                "progress_percent": round(self.progress_percent, 1),
                "elapsed_seconds": max(0, int(time.monotonic() - self.setup_started_at)) if self.setup_started_at else 0,
                "eta_seconds": self._estimate_eta_seconds(),
                "logs": self.logs[-50:],  # 50 dernières lignes de logs
                "error_message": self.error_message,
                "app_state": self.state_mgr.get_state(),
            }

    def add_log(self, message: str) -> None:
        """Ajoute un message d'information horodaté aux logs."""
        timestamp = time.strftime("%H:%M:%S")
        entry = f"[{timestamp}] {message}"
        with self.lock:
            self.logs.append(entry)
            print(entry, flush=True)

    def start_setup(self, selected_models: list[dict[str, Any]], backend: str = "auto", selected_asset: Optional[dict[str, Any]] = None) -> bool:
        """Démarre le pipeline d'installation en arrière-plan."""
        with self.lock:
            if self.status in {"running", "finalizing"}:
                return False
            self.status = "running"
            self.storage.set_setting("setup_deferred", "false")
            self.current_step_index = 0
            self.progress_percent = 5.0
            self.setup_started_at = time.monotonic()
            self.progress_samples.clear()
            self.progress_samples.append((self.setup_started_at, self.progress_percent))
            self.error_message = None
            self.cancel_event.clear()
            self.setup_process = None
            self.active_downloader = None
            self.active_download_id = None
            self.logs.clear()
            for s in self.steps:
                s["status"] = "pending"

        thread = threading.Thread(target=self._run_pipeline, args=(selected_models, backend, selected_asset), daemon=True)
        thread.start()
        return True

    def _run_pipeline(self, selected_models: list[dict[str, Any]], backend: str = "auto", selected_asset: Optional[dict[str, Any]] = None) -> None:
        """Exécute les 4 étapes du setup séquentiellement avec streaming des logs."""
        try:
            self._check_cancelled()
            if not selected_models:
                raise ValueError("Choisissez au moins un modèle avant l'installation")
            if backend not in {"auto", "cpu", "cuda", "vulkan", "metal", "npu"}:
                raise ValueError("Backend d'installation invalide")
            from models_mgr.downloader import ModelDownloader
            validator = ModelDownloader(storage=self.storage)
            for item in selected_models:
                self._check_cancelled()
                repo, filename = item.get("repo", ""), item.get("filename", "")
                if not repo or not filename:
                    raise ValueError("Modèle sélectionné incomplet")
                validator.validate_reference(repo if repo != "local" else "local/model", filename)
                if not (AI_SERVER_DIR / "models" / filename).is_file():
                    if repo == "local":
                        raise ValueError(f"Fichier local {filename} absent")
            primary_model = selected_models[0] if selected_models else {
                "repo": "mistralai/Ministral-3-3B-Instruct-2512-GGUF",
                "filename": "Ministral-3-3B-Instruct-2512-Q4_K_M.gguf",
            }

            port_state = probe_beacon_port(beacon_port())
            external_beacon = self.is_external_beacon()
            if port_state["state"] != "free" and not (external_beacon and port_state["state"] == "beacon"):
                raise RuntimeError(f"Le port {beacon_port()} est déjà occupé. Choisissez un autre port avant de lancer l’installation.")
            self.add_log("Démarrage du processus d'installation d'ETU-AI...")

            # -----------------------------------------------------------------
            # Étape 1 & 2 : Préparation de llama-server et MAIA-Beacon
            # -----------------------------------------------------------------
            self._set_step_status(0, "running", progress=15.0)
            self.add_log(f"Configuration du modèle initial : {primary_model.get('filename')}")

            # Mise à jour de config.json dans ai-server avec le modèle choisi
            config_json_path = AI_SERVER_DIR / "config.json"
            cfg_data = {}
            if config_json_path.exists():
                with open(config_json_path, "r", encoding="utf-8") as f:
                    cfg_data = json.load(f)
            cfg_data["default_model_repo"] = primary_model.get("repo", "mistralai/Ministral-3-3B-Instruct-2512-GGUF")
            cfg_data["default_model_file"] = primary_model.get("filename", "Ministral-3-3B-Instruct-2512-Q4_K_M.gguf")
            cfg_data["backend"] = backend
            if selected_asset:
                cfg_data["llama_release_tag"] = selected_asset["tag"]
                if selected_asset.get("sha256"):
                    hashes = cfg_data.get("binary_sha256") or {}
                    hashes[selected_asset["name"]] = selected_asset["sha256"]
                    cfg_data["binary_sha256"] = hashes
            atomic_json(config_json_path, cfg_data)

            # Lancement de beacon.py --setup-only pour préparer les binaires & venv
            self.add_log("Préparation des binaires et de l'environnement virtuel...")
            env = os.environ.copy()
            env["PYTHONPATH"] = str(AI_SERVER_DIR) + os.pathsep + env.get("PYTHONPATH", "")

            cmd_setup = [sys.executable, "beacon.py", "--setup-only"]
            if selected_asset:
                cmd_setup.extend([
                    "--server-variant", selected_asset["variant"],
                    "--server-asset-name", selected_asset["name"],
                    "--server-asset-url", selected_asset["url"],
                ])
            proc = self._start_tracked_process(
                cmd_setup,
                cwd=str(AI_SERVER_DIR),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            if proc.stdout:
                for line in proc.stdout:
                    clean = line.rstrip()
                    if clean:
                        self.add_log(clean)
                        if "llama-server" in clean.lower():
                            self._set_step_status(0, "running", progress=25.0)
                        if "beacon" in clean.lower():
                            self._set_step_status(1, "running", progress=40.0)

            ret = proc.wait()
            with self.lock:
                self.setup_process = None
            self._check_cancelled()
            if ret != 0:
                raise RuntimeError(f"Échec de la préparation Beacon / llama-server (code {ret})")

            self._set_step_status(0, "completed")
            self._set_step_status(1, "completed", progress=50.0)
            self.add_log("[OK] Moteur llama-server et superviseur MAIA-Beacon prêts !")
            self.state_mgr.update_state({
                "installed_components": {
                    "llama_server": {"installed": True, "status": "ready", "path": str(AI_SERVER_DIR / "bin")},
                    "beacon": {"installed": True, "status": "configured", "port": beacon_port()},
                }
            })

            # -----------------------------------------------------------------
            # Étape 3 : Téléchargement des modèles sélectionnés
            # -----------------------------------------------------------------
            self._set_step_status(2, "running", progress=55.0)
            from models_mgr.downloader import ModelDownloader

            downloader = ModelDownloader(storage=self.storage)
            with self.lock:
                self.active_downloader = downloader
            for idx, model_info in enumerate(selected_models):
                self._check_cancelled()
                repo = model_info.get("repo")
                filename = model_info.get("filename")
                if not repo or not filename:
                    continue

                dest_file = AI_SERVER_DIR / "models" / filename
                if dest_file.exists() and dest_file.stat().st_size > 1024 * 1024:
                    size_gib = round(dest_file.stat().st_size / (1024 ** 3), 2)
                    self.add_log(f"Modèle '{filename}' ({size_gib} Go) déjà présent localement. Téléchargement ignoré.")
                    self.storage.register_model(
                        filename=filename,
                        repo=repo if repo != "local" else "Modèle Local",
                        size_bytes=dest_file.stat().st_size,
                    )
                    self.state_mgr.record_installed_model(
                        filename=filename,
                        repo=repo,
                        size_bytes=dest_file.stat().st_size,
                        npu_compatible=bool(model_info.get("npu_compatible", False)),
                        quant=model_info.get("quant", "Q4_K_M"),
                    )
                    self._set_step_status(2, "running", progress=80.0)
                else:
                    self.add_log(f"Téléchargement du modèle {idx + 1}/{len(selected_models)} : {filename} depuis {repo}...")
                    task_id = downloader.start_download(repo, filename)
                    with self.lock:
                        self.active_download_id = task_id
                        cancelled_while_starting = self.cancel_event.is_set()
                    if cancelled_while_starting:
                        downloader.cancel_download(task_id)
                        self._check_cancelled()
                    while True:
                        self._check_cancelled()
                        time.sleep(1)
                        t = downloader.get_task(task_id)
                        if not t:
                            break
                        if t["status"] == "downloading":
                            self.add_log(f"-> {filename} : {t['percentage']}% ({t['speed_mbps']} Mo/s)")
                            # Ajustement du progrès entre 55% et 80%
                            step_progress = 55.0 + (t["percentage"] * 0.25)
                            self._set_step_status(2, "running", progress=step_progress)
                        elif t["status"] == "completed":
                            self.add_log(f"[OK] {filename} téléchargé avec succès !")
                            self.state_mgr.record_installed_model(
                                filename=filename,
                                repo=repo,
                                size_bytes=dest_file.stat().st_size if dest_file.exists() else 0,
                                npu_compatible=bool(model_info.get("npu_compatible", False)),
                                quant=model_info.get("quant", "Q4_K_M"),
                            )
                            break
                        elif t["status"] == "error":
                            raise RuntimeError(f"Erreur téléchargement {filename}: {t.get('error_message')}")
                        elif t["status"] == "cancelled":
                            self._check_cancelled()
                            raise RuntimeError(f"Téléchargement annulé : {filename}")
                    with self.lock:
                        self.active_download_id = None

            self._set_step_status(2, "completed", progress=85.0)

            if external_beacon:
                self._set_step_status(3, "running", progress=90.0)
                self.add_log("MAIA-Beacon externe déjà validé ; son démarrage reste contrôlé par son application.")
                if not self.is_beacon_online():
                    raise RuntimeError("Le Beacon externe ne répond plus sur le port configuré.")
                with self.lock:
                    self.status = "finalizing"
                self._set_step_status(3, "completed", progress=100.0)
                self.add_log("Réparation d’ETU-AI terminée avec succès. Le Beacon externe reste actif.")
                self.storage.set_setting("setup_completed", "true")
                self.storage.set_setting("setup_deferred", "false")
                self.state_mgr.mark_setup_completed(
                    primary_model=primary_model.get("filename"),
                    installed_models=selected_models,
                )
                with self.lock:
                    self.status = "completed"
                return

            # -----------------------------------------------------------------
            # Étape 4 : Démarrage du service Beacon en arrière-plan
            # -----------------------------------------------------------------
            self._set_step_status(3, "running", progress=90.0)
            self.add_log(f"Démarrage du service local MAIA-Beacon sur le port {beacon_port()}...")

            if probe_beacon_port(beacon_port())["state"] != "free":
                raise RuntimeError(f"Le port {beacon_port()} est devenu occupé pendant l’installation. Choisissez un autre port.")
            cmd_run = [sys.executable, "beacon.py"]
            self.beacon_process = self._start_tracked_process(
                cmd_run,
                cwd=str(AI_SERVER_DIR),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self._check_cancelled()

            # Thread de lecture des logs de Beacon
            def stream_beacon_logs():
                if self.beacon_process and self.beacon_process.stdout:
                    for l in self.beacon_process.stdout:
                        clean_l = l.rstrip()
                        if clean_l:
                            self.add_log(f"[Beacon] {clean_l}")

            threading.Thread(target=stream_beacon_logs, daemon=True).start()

            # Attente de disponibilité de Beacon
            self.add_log("Validation de l'API Beacon et du chargement du modèle...")
            # Loading a multi-gigabyte model can take longer than Beacon's API boot.
            # Keep polling while exposing the last observed state in the setup logs.
            startup_timeout = max(300, int(cfg_data.get("startup_timeout_seconds", 300)))
            deadline = time.monotonic() + startup_timeout
            service_ready = False
            selection_started = False
            last_status: dict[str, Any] = {}
            next_diagnostic = time.monotonic() + 15
            while time.monotonic() < deadline:
                self._check_cancelled()
                if self.beacon_process.poll() is not None:
                    raise RuntimeError(f"Le processus Beacon s'est arrêté prématurément (code {self.beacon_process.returncode})")
                try:
                    with urllib.request.urlopen(beacon_url() + "/api/status", timeout=3) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if isinstance(payload, dict):
                        last_status = payload
                except (OSError, ValueError, UnicodeError):
                    last_status = {}

                if last_status.get("status") == "error":
                    raise RuntimeError(last_status.get("error_message") or "MAIA-Beacon a échoué au chargement du modèle.")

                if last_status.get("type") == "beacon" and not selection_started:
                    available = last_status.get("available_models")
                    if isinstance(available, list) and not any(
                        self._model_names_match(model, primary_model["filename"]) for model in available
                    ):
                        raise RuntimeError(
                            f"MAIA-Beacon répond, mais ne trouve pas le modèle « {primary_model['filename']} » dans son dossier de modèles."
                        )
                    selection = {
                        "model": Path(primary_model["filename"]).stem,
                        "context_size": int(cfg_data.get("context_size", 4096)),
                        "thinking": True,
                        "thinking_effort": "medium",
                    }
                    request = urllib.request.Request(
                        beacon_url() + "/api/select",
                        data=json.dumps(selection).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(request, timeout=15) as response:
                            result = json.loads(response.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        try:
                            details = json.loads(exc.read().decode("utf-8"))
                            reason = details.get("detail") or details.get("error") or str(exc)
                        except (ValueError, UnicodeError):
                            reason = str(exc)
                        raise RuntimeError(f"MAIA-Beacon a refusé le chargement du modèle : {reason}") from exc
                    if isinstance(result, dict) and (result.get("status") == "error" or result.get("success") is False):
                        raise RuntimeError(result.get("message") or result.get("error") or "MAIA-Beacon a refusé le chargement du modèle.")
                    selection_started = True
                    self.add_log(f"[i] Chargement du modèle « {primary_model['filename']} » demandé à MAIA-Beacon.")

                if time.monotonic() >= next_diagnostic:
                    state = last_status.get("status", "API indisponible")
                    active = last_status.get("active_model") or "aucun modèle actif"
                    self.add_log(f"[i] Démarrage toujours en cours : état Beacon « {state} », modèle « {active} ».")
                    next_diagnostic = time.monotonic() + 30
                if last_status.get("status") == "running" and self._model_names_match(
                    last_status.get("active_model"), primary_model["filename"]
                ):
                    service_ready = True
                    break
                time.sleep(1)

            if not service_ready:
                state = last_status.get("status", "API indisponible")
                active = last_status.get("active_model") or "aucun modèle actif"
                raise RuntimeError(f"Délai dépassé après {startup_timeout // 60} min : MAIA-Beacon répond avec l'état « {state} » et le modèle « {active} ».")

            with self.lock:
                self._check_cancelled()
                self.status = "finalizing"
            self._set_step_status(3, "completed", progress=100.0)
            self.add_log(f"[OK] MAIA-Beacon est en ligne sur {beacon_url()} !")
            self.add_log("Installation d'ETU-AI terminée avec succès !")
            self.storage.set_setting("setup_completed", "true")
            self.storage.set_setting("setup_deferred", "false")
            self.state_mgr.mark_setup_completed(
                primary_model=primary_model.get("filename"),
                installed_models=selected_models,
            )
            with self.lock:
                self.status = "completed"

        except InterruptedError:
            self.storage.set_setting("setup_deferred", "true")
            with self.lock:
                if 0 <= self.current_step_index < len(self.steps) and self.steps[self.current_step_index]["status"] == "running":
                    self.steps[self.current_step_index]["status"] = "cancelled"
                self.status = "cancelled"
                self.error_message = None
            self.add_log("[i] Installation annulée. Les modèles déjà présents sont conservés.")
        except Exception as e:
            self.storage.set_setting("setup_deferred", "true")
            with self.lock:
                if 0 <= self.current_step_index < len(self.steps) and self.steps[self.current_step_index]["status"] == "running":
                    self.steps[self.current_step_index]["status"] = "error"
                self.status = "error"
                self.error_message = str(e)
            self.add_log(f"[ERREUR] Échec de l'installation : {e}")
        finally:
            with self.lock:
                self.setup_process = None
                self.active_downloader = None
                self.active_download_id = None

    def _set_step_status(self, step_idx: int, status: str, progress: Optional[float] = None) -> None:
        """Met à jour l'état d'une étape et la jauge de progression."""
        with self.lock:
            self.current_step_index = step_idx
            if 0 <= step_idx < len(self.steps):
                self.steps[step_idx]["status"] = status
            if progress is not None:
                self.progress_percent = progress
                now = time.monotonic()
                self.progress_samples.append((now, progress))
                while self.progress_samples and now - self.progress_samples[0][0] > 90:
                    self.progress_samples.popleft()

    def _estimate_eta_seconds(self) -> Optional[int]:
        """Estimate remaining time from observed overall progress; omit it while stalled."""
        if self.status != "running" or len(self.progress_samples) < 2:
            return None
        start_time, start_progress = self.progress_samples[0]
        end_time, end_progress = self.progress_samples[-1]
        now = time.monotonic()
        if now - end_time > 90:
            return None
        elapsed = end_time - start_time
        rate = (end_progress - start_progress) / elapsed if elapsed > 0 else 0
        if elapsed < 10 or rate < 0.015:
            return None
        return max(0, min(24 * 60 * 60, int((100 - self.progress_percent) / rate)))


# Instance globale partagée
wizard_manager = SetupWizardManager()
