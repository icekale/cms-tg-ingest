from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.cms_updater import CmsVersionChecker, docker_pull_image
from app.task_store import TaskStore


ROOT = Path(__file__).resolve().parents[1]
UPDATE_SCRIPT = ROOT / "scripts" / "cms-strm-guard" / "update-cms.sh"


class _Cms:
    def __init__(self, version: str = "0.4.9.1") -> None:
        self.version = version

    def get_version(self) -> str:
        return self.version


class CmsUpgradeRegressionTests(unittest.TestCase):
    def _fake_docker(self, directory: Path) -> tuple[Path, Path]:
        directory.mkdir(parents=True, exist_ok=True)
        log = directory / "docker.log"
        docker = directory / "docker"
        docker.write_text(
            r'''#!/usr/bin/env bash
set -u
log="${FAKE_DOCKER_LOG:?}"
printf '%s\n' "$*" >> "$log"
if [[ "${1:-}" == "compose" ]]; then
    shift
    command="${1:-}"
    shift || true
    case "$command" in
        config)
            service="${CMS_SERVICE:-cloud-media-sync}"
            image=$(awk -v wanted="$service" '
                function service_name(line) {
                    sub(/^  /, "", line)
                    sub(/:.*/, "", line)
                    return line
                }
                substr($0, 1, 2) == "  " && substr($0, 1, 4) != "    " {
                    active=(service_name($0) == wanted)
                }
                active && substr($0, 1, 10) == "    image:" {
                    value=$0
                    sub(/^    image:[[:space:]]*/, "", value)
                    print value
                    exit
                }
            ' docker-compose.yml)
            [[ -n "$image" ]] || exit 1
            printf '{"services":{"%s":{"image":"%s"}}}\n' "$service" "$image"
            ;;
        pull)
            [[ "${FAKE_PULL_FAIL:-0}" != 1 ]] || exit 1
            ;;
        up)
            if [[ "${FAKE_UP_FAIL_ONCE:-0}" == 1 && ! -e "${FAKE_UP_MARKER:?}" ]]; then
                : > "$FAKE_UP_MARKER"
                exit 1
            fi
            ;;
        ps)
            printf '%s\n' "${FAKE_CONTAINER_ID:?}"
            ;;
        *)
            exit 1
            ;;
    esac
    exit 0
fi
case "${1:-}" in
    inspect)
        printf '2026-12-09T10:00:00Z\n'
        ;;
    logs)
        if [[ "${FAKE_VERIFY_FAIL:-0}" == 1 ]]; then
            printf 'CMS started without guard markers\n'
        else
            printf '%s\n' \
                'STRM-GUARD installed on MediaSync.delete_local_file' \
                'STRM-GUARD direct-strm-suppressor installed on app.core.media_sync.create_strm_file' \
                'STRM-GUARD os-level delete-protect installed on os.remove/os.unlink'
        fi
        ;;
    *)
        exit 1
        ;;
esac
''',
            encoding="utf-8",
        )
        docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
        sleep = directory / "sleep"
        sleep.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        sleep.chmod(sleep.stat().st_mode | stat.S_IXUSR)
        return docker, log

    def _run_update(self, root: Path, *, verify_fail: bool = False) -> subprocess.CompletedProcess[str]:
        _docker, log = self._fake_docker(root / "bin")
        environment = os.environ.copy()
        environment.update(
            {
                "PATH": f"{root / 'bin'}:{environment['PATH']}",
                "CMS_SERVICE": "media",
                "CMS_GUARD_FILE": str(root / "guard.py"),
                "FAKE_CONTAINER_ID": "0123456789abcdef0123",
                "FAKE_DOCKER_LOG": str(log),
                "FAKE_VERIFY_FAIL": "1" if verify_fail else "0",
            }
        )
        return subprocess.run(
            ["bash", str(UPDATE_SCRIPT), str(root), "2.0.0"],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )

    def _compose(self, root: Path) -> Path:
        compose = root / "docker-compose.yml"
        compose.write_text(
            """services:
  database:
    image: postgres:16
  media:
    image: imaliang/cloud-media-sync:1.0.0
    container_name: media
""",
            encoding="utf-8",
        )
        (root / "guard.py").write_text("# guard fixture\n", encoding="utf-8")
        return compose

    def test_custom_service_changes_only_target_and_verifies_new_container_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            compose = self._compose(root)
            result = self._run_update(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            text = compose.read_text(encoding="utf-8")
            self.assertIn("image: postgres:16", text)
            self.assertIn("image: imaliang/cloud-media-sync:2.0.0", text)
            self.assertIn("container_name: media", text)
            docker_log = (root / "bin" / "docker.log").read_text(encoding="utf-8")
            self.assertIn("inspect --format", docker_log)
            self.assertIn("0123456789abcdef0123", docker_log)
            self.assertIn("compose ps -q media", docker_log)

    def test_guard_validation_failure_restores_original_compose(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            compose = self._compose(root)
            original = compose.read_text(encoding="utf-8")
            result = self._run_update(root, verify_fail=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(compose.read_text(encoding="utf-8"), original)
            self.assertIn("已重新应用原配置", result.stderr)

    def test_http_200_with_embedded_docker_error_is_failure(self) -> None:
        class Response(io.BytesIO):
            status = 200

            def __init__(self) -> None:
                super().__init__(b'{"status":"pulling"}\n{"error":"denied","errorDetail":{"message":"denied"}}\n')

        class Connection:
            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def request(self, *_args, **_kwargs) -> None:
                pass

            def getresponse(self) -> Response:
                return Response()

            def close(self) -> None:
                pass

        with patch("app.cms_updater._UnixHTTPConnection", Connection):
            result = docker_pull_image("/tmp/fake.sock", "imaliang/cloud-media-sync:2.0.0")
        self.assertEqual(result, "pull failed: denied")

    def test_stop_error_never_reports_success(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TaskStore(Path(temporary) / "tasks.db")
            checker = CmsVersionChecker(
                store,
                _Cms(),
                enabled=True,
                image="imaliang/cloud-media-sync:latest",
                container="media",
                docker_socket="/tmp/fake.sock",
            )
            calls: list[tuple[str, str]] = []
            with patch.multiple(
                "app.cms_updater",
                docker_pull_image=lambda *_args, **_kwargs: "pulled",
                docker_inspect_container=lambda *_args, **_kwargs: {"Config": {}, "HostConfig": {}, "NetworkSettings": {}},
                docker_rename_container=lambda _socket, name, new: calls.append(("rename", f"{name}->{new}")) or "",
                docker_stop_container=lambda _socket, name: calls.append(("stop", name)) or "stop failed status=500",
                docker_start_container=lambda _socket, name: calls.append(("start", name)) or "",
            ):
                payload = checker.upgrade("2.0.0")
            self.assertEqual(payload["upgrade_status"], "failed")
            self.assertIn("stop failed status=500", payload["upgrade_error"])
            self.assertNotEqual(payload["upgrade_status"], "succeeded")
            self.assertIn(("rename", "media-pre-upgrade->media"), calls)

    def test_rollback_error_is_reported_as_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = TaskStore(Path(temporary) / "tasks.db")
            checker = CmsVersionChecker(
                store,
                _Cms(),
                enabled=True,
                image="imaliang/cloud-media-sync:latest",
                container="media",
                docker_socket="/tmp/fake.sock",
            )
            with patch.multiple(
                "app.cms_updater",
                docker_pull_image=lambda *_args, **_kwargs: "pulled",
                docker_inspect_container=lambda *_args, **_kwargs: {"Config": {}, "HostConfig": {}, "NetworkSettings": {}},
                docker_rename_container=lambda _socket, name, new: "" if name == "media" else "rollback rename failed",
                docker_stop_container=lambda *_args, **_kwargs: "stop failed status=500",
            ):
                payload = checker.upgrade("2.0.0")
            self.assertEqual(payload["upgrade_status"], "failed")
            self.assertIn("回滚失败", payload["upgrade_error"])
            self.assertIn("rollback rename failed", payload["upgrade_error"])


if __name__ == "__main__":
    unittest.main()
