from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from cutpoint_lab.plugin_runner import (
    PluginError,
    PluginExitCode,
    build_plugin_command,
    compute_plugin_lock_sha8,
    run_plugin,
)


MOCK_WORKER_SOURCE = textwrap.dedent(
    """\
    from __future__ import annotations
    import argparse
    import json
    import os
    import sys
    import time
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="ok")
    parser.add_argument("--in", dest="in_path", default=None)
    parser.add_argument("--out", dest="out_path", default=None)
    parser.add_argument("--exit-code", type=int, default=0)
    parser.add_argument("--sleep", type=float, default=0.0)
    args = parser.parse_args()

    if args.mode == "progress":
        print("non-json noisy diagnostic line", flush=True)
        print(json.dumps({"event": "progress", "pct": 25, "stage": "load", "msg": "loading"}), flush=True)
        print(json.dumps({"event": "progress", "pct": 100, "stage": "done", "msg": "finished"}), flush=True)
        print("stderr diagnostic ok", file=sys.stderr, flush=True)

    if args.mode == "leak_stderr":
        secret = os.environ.get("ALLOWED_SECRET_KEY", "")
        print(f"debug leaked value={secret}", file=sys.stderr, flush=True)

    if args.sleep > 0:
        time.sleep(args.sleep)

    in_data = None
    if args.in_path:
        in_data = json.loads(Path(args.in_path).read_text(encoding="utf-8"))

    if args.out_path and args.mode != "no_out":
        payload = {
            "ok": args.exit_code == 0,
            "received": in_data,
            "env_check": {
                "ALLOWED_SECRET_KEY": os.environ.get("ALLOWED_SECRET_KEY"),
                "VAULT_ONLY_KEY": os.environ.get("VAULT_ONLY_KEY"),
                "UNRELATED_HOST_SECRET": os.environ.get("UNRELATED_HOST_SECRET"),
                "HF_ENDPOINT": os.environ.get("HF_ENDPOINT"),
                "CUSTOM_EXTRA": os.environ.get("CUSTOM_EXTRA"),
            },
            "warnings": ["demo-warning"],
        }
        Path(args.out_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    sys.exit(args.exit_code)
    """
)


class PluginRunnerTests(unittest.TestCase):
    def _create_mock_repo(self, tmp: str, plugin_name: str = "demo_plug") -> tuple[Path, Path]:
        repo = Path(tmp) / "repo"
        plugin_dir = repo / "plugins" / plugin_name
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "worker.py").write_text(MOCK_WORKER_SOURCE, encoding="utf-8")
        (plugin_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        (plugin_dir / "plugin.toml").write_text(
            '[plugin]\nname = "demo_plug"\nversion = "1.0.0"\nentry = "worker.py"\n',
            encoding="utf-8",
        )
        return repo, plugin_dir

    def test_ndjson_progress_io_whitelist_env_and_mirror_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._create_mock_repo(tmp)
            vault_file = Path(tmp) / "api-vault.env"
            vault_file.write_text(
                "# comment\nexport VAULT_ONLY_KEY='vault-secret-999'\nOTHER_KEY=should-not-leak\n",
                encoding="utf-8",
            )
            out_path = Path(tmp) / "out" / "result.json"
            progress_seen: list[dict] = []

            patched_env = {
                "CUTPOINT_PLUGIN_PYTHON_DEMO_PLUG": sys.executable,
                "ALLOWED_SECRET_KEY": "env-secret-123",
                "UNRELATED_HOST_SECRET": "host-super-secret",
            }
            # 确保清理可能干扰镜像默认值的 HF_ENDPOINT / TALKCUT_MIRROR
            clean_environ = {
                k: v
                for k, v in os.environ.items()
                if k not in {"HF_ENDPOINT", "TALKCUT_MIRROR", "ALLOWED_SECRET_KEY", "VAULT_ONLY_KEY", "UNRELATED_HOST_SECRET"}
            }
            clean_environ.update(patched_env)

            with mock.patch.dict(os.environ, clean_environ, clear=True):
                res = run_plugin(
                    "demo_plug",
                    ["--mode", "progress"],
                    input_payload={"task": "hello"},
                    output_path=out_path,
                    secret_keys=("ALLOWED_SECRET_KEY", "VAULT_ONLY_KEY"),
                    on_progress=progress_seen.append,
                    env_extra={"CUSTOM_EXTRA": "yes"},
                    repo_root=repo,
                    vault_path=vault_file,
                )

            self.assertTrue(res.ok)
            self.assertEqual(res.exit_code, int(PluginExitCode.OK))
            self.assertEqual(res.exit_category, PluginExitCode.OK)
            self.assertEqual(len(progress_seen), 2)
            self.assertEqual([e["pct"] for e in progress_seen], [25, 100])
            self.assertEqual(res.stdout_lines, ["non-json noisy diagnostic line"])
            self.assertIn("stderr diagnostic ok", res.stderr)
            self.assertIsNotNone(res.output_data)
            assert res.output_data is not None
            self.assertEqual(res.output_data["received"], {"task": "hello"})
            self.assertEqual(res.warnings, ["demo-warning"])

            env_check = res.output_data["env_check"]
            # 白名单密钥精准注入（分别来自 env 与 vault），无关宿主密钥绝不透传
            self.assertEqual(env_check["ALLOWED_SECRET_KEY"], "env-secret-123")
            self.assertEqual(env_check["VAULT_ONLY_KEY"], "vault-secret-999")
            self.assertIsNone(env_check["UNRELATED_HOST_SECRET"])
            # 未显式设置 HF_ENDPOINT 时自动注入国内镜像默认
            self.assertEqual(env_check["HF_ENDPOINT"], "https://hf-mirror.com")
            self.assertEqual(env_check["CUSTOM_EXTRA"], "yes")

    def test_explicit_hf_endpoint_not_overridden_and_stderr_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._create_mock_repo(tmp)
            out_path = Path(tmp) / "res.json"
            clean_environ = dict(os.environ)
            clean_environ["CUTPOINT_PLUGIN_PYTHON_DEMO_PLUG"] = sys.executable
            clean_environ["HF_ENDPOINT"] = "https://huggingface.co"
            clean_environ["ALLOWED_SECRET_KEY"] = "sk-topsecret-value-888"

            with mock.patch.dict(os.environ, clean_environ, clear=True):
                res = run_plugin(
                    "demo_plug",
                    ["--mode", "leak_stderr"],
                    output_path=out_path,
                    secret_keys=("ALLOWED_SECRET_KEY",),
                    repo_root=repo,
                )

            self.assertTrue(res.ok)
            assert res.output_data is not None
            self.assertEqual(res.output_data["env_check"]["HF_ENDPOINT"], "https://huggingface.co")
            # stderr 中意外打印的密钥值必须被脱敏
            self.assertNotIn("sk-topsecret-value-888", res.stderr)
            self.assertIn("[REDACTED]", res.stderr)

    def test_exit_code_classification_and_check_raises_plugin_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._create_mock_repo(tmp)
            env = dict(os.environ)
            env["CUTPOINT_PLUGIN_PYTHON_DEMO_PLUG"] = sys.executable

            cases = [
                (2, PluginExitCode.BAD_ARGS),
                (10, PluginExitCode.MISSING_DEP),
                (11, PluginExitCode.MISSING_CRED),
                (12, PluginExitCode.NET_ERROR),
                (13, PluginExitCode.GATE_BLOCKED),
                (20, PluginExitCode.RUNTIME_ERROR),
                (99, PluginExitCode.RUNTIME_ERROR),
            ]
            with mock.patch.dict(os.environ, env, clear=True):
                for raw_code, expected in cases:
                    with self.subTest(raw_code=raw_code):
                        res = run_plugin(
                            "demo_plug",
                            ["--exit-code", str(raw_code)],
                            repo_root=repo,
                        )
                        self.assertFalse(res.ok)
                        self.assertEqual(res.exit_code, raw_code)
                        self.assertEqual(res.exit_category, expected)

                with self.assertRaises(PluginError) as ctx:
                    run_plugin(
                        "demo_plug",
                        ["--exit-code", "11"],
                        repo_root=repo,
                        check=True,
                    )
                self.assertEqual(ctx.exception.exit_category, PluginExitCode.MISSING_CRED)

    def test_timeout_terminates_process_and_returns_124(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._create_mock_repo(tmp)
            env = dict(os.environ)
            env["CUTPOINT_PLUGIN_PYTHON_DEMO_PLUG"] = sys.executable

            with mock.patch.dict(os.environ, env, clear=True):
                res = run_plugin(
                    "demo_plug",
                    ["--sleep", "5"],
                    timeout_sec=0.35,
                    repo_root=repo,
                )
            self.assertFalse(res.ok)
            self.assertEqual(res.exit_code, int(PluginExitCode.TIMEOUT))
            self.assertEqual(res.exit_category, PluginExitCode.TIMEOUT)
            self.assertIsNotNone(res.error)
            assert res.error is not None
            self.assertEqual(res.error["code"], "PLUGIN_TIMEOUT")

    def test_uv_command_construction_and_external_venv_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, plugin_dir = self._create_mock_repo(tmp, "broll_engine")
            cache_root = Path(tmp) / "cache"
            lock_sha8 = compute_plugin_lock_sha8(plugin_dir)
            self.assertEqual(len(lock_sha8), 8)

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("CUTPOINT_PLUGIN_PYTHON_")}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                cmd, uv_env, using_uv = build_plugin_command(
                    "broll_engine",
                    ["--action", "scan"],
                    repo_root=repo,
                    cache_root=cache_root,
                )

            self.assertTrue(using_uv)
            self.assertEqual(cmd[1:4], ["run", "--project", str(plugin_dir.resolve())])
            self.assertIn("--frozen", cmd)
            self.assertEqual(
                uv_env["UV_PROJECT_ENVIRONMENT"],
                str(cache_root / "venvs" / f"broll_engine-{lock_sha8}"),
            )


if __name__ == "__main__":
    unittest.main()
