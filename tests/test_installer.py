"""Run the actual Bash installer with isolated OS/package/service shims."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "install.sh"
DISPATCH = r"""
import json, os, pathlib, shutil, sys
root = pathlib.Path(os.environ['INSTALL_TEST_ROOT'])
cfg = json.loads((root/'state.json').read_text())
cmd, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
with (root/'calls.jsonl').open('a') as f:
    f.write(json.dumps([cmd, *args])+'\n')
def save():
    (root/'state.json').write_text(json.dumps(cfg))
def command(name):
    p=root/'bin'/name
    shutil.copy(root/'dispatch',p); p.chmod(0o755)
if cmd=='id':
    print(cfg.get('uid',0))
elif cmd=='uname':
    print('Linux')
elif cmd=='sudo':
    if args==['-v']:
        sys.exit(cfg.get('sudo_fail',0))
    os.execvpe(args[0],args,os.environ)
elif cmd=='apt-get':
    action='install' if 'install' in args else 'update'
    if cfg.get('apt_fail')==action: sys.exit(1)
    if action=='install':
        cfg['python']=cfg.get('apt_python','3.12')
        if not cfg.get('versioned_venv') or any(a.endswith('-venv') and a!='python3-venv' for a in args):
            cfg['modules']=True
        command('python3'); command('git'); command('curl'); save()
elif cmd.startswith('python'):
    if '-c' in args:
        code=args[args.index('-c')+1]
        if 'sys.version_info <' in code:
            sys.exit(tuple(map(int,cfg.get('python','3.12').split('.'))) < (3,11))
        if 'import ssl' in code: sys.exit(0 if cfg.get('modules',True) else 1)
        if '%d.%d' in code: print(cfg.get('python','3.12'))
    elif args[:2]==['-m','venv']:
        dest=pathlib.Path(args[2])/'bin'; dest.mkdir(parents=True,exist_ok=True)
        for name in ['python','playerokhelper']:
            shutil.copy(root/'dispatch',dest/name); (dest/name).chmod(0o755)
    elif args[:2]==['-m','pip']:
        if '--version' in args: sys.exit(1 if cfg.get('pip_missing') else 0)
        sys.exit(cfg.get('pip_fail',0))
    elif args[:2]==['-m','ensurepip']:
        cfg['pip_missing']=False; save()
elif cmd=='git':
    if 'clone' in args:
        dest=pathlib.Path(args[-1]); (dest/'src/shopbot').mkdir(parents=True)
        (dest/'pyproject.toml').write_text('project'); (dest/'.git').mkdir()
    elif args[-3:]==['remote','get-url','origin']:
        print(cfg.get('origin','https://github.com/renderr03/PlayerokHelper.git'))
    elif '--show-current' in args: print('main')
    elif 'diff' in args: sys.exit(cfg.get('dirty',0))
elif cmd=='playerokhelper':
    sys.exit(cfg.get(args[0]+'_fail',0) or (cfg.get('telegram-check_fail',0) if '--verify-telegram' in args else 0))
elif cmd=='curl' and cfg.get('loader'):
    print('echo LOADER_STARTED')
"""


def run_installer(
    tmp_path, *, config=None, missing=(), local=True, extra_env=None, existing=False, loader=False
):
    cfg = {"python": "3.12", "modules": True, **(config or {})}
    shims = tmp_path / "bin"
    shims.mkdir()
    dispatch = tmp_path / "dispatch"
    dispatch.write_text("#!" + sys.executable + "\n" + DISPATCH)
    dispatch.chmod(0o755)
    for name in ["id", "uname", "apt-get", "sudo", "python3", "git", "curl", "systemctl"]:
        if name not in missing:
            shutil.copy(dispatch, shims / name)
    for name in ["dirname", "env", "bash"]:
        (shims / name).symlink_to(shutil.which(name))
    (tmp_path / "state.json").write_text(json.dumps(cfg))
    (tmp_path / "os-release").write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
    project = tmp_path / "project"
    directory = project if local else tmp_path / "loader"
    directory.mkdir()
    text = SCRIPT.read_text().replace("/etc/os-release", str(tmp_path / "os-release"))
    text = text.replace("/run/systemd/system", str(tmp_path / "systemd"))
    script = directory / "install.sh"
    script.write_text(text)
    if local:
        (project / "src/shopbot").mkdir(parents=True)
        (project / "pyproject.toml").write_text("project")
        (project / ".env").write_text("PRIVATE_CONFIGURATION=keep-me\n")
    if existing:
        (project / ".git").mkdir()
        dest = project / ".venv/bin"
        dest.mkdir(parents=True)
        for name in ["python", "playerokhelper"]:
            shutil.copy(dispatch, dest / name)
    environment = {
        **os.environ,
        "PATH": str(shims),
        "INSTALL_TEST_ROOT": str(tmp_path),
        "SHOPBOT_AUTOSTART": "0",
        "SHOPBOT_INSTALL_DIR": str(project),
        **(extra_env or {}),
    }
    command = ["/bin/bash", str(script)]
    if loader:
        docs = SCRIPT.parent / "docs/INSTALLATION.md"
        command = ["/bin/bash", "-c", docs.read_text().split("```bash\n", 1)[1].split("\n```", 1)[0]]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10)
    calls_file = tmp_path / "calls.jsonl"
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()] if calls_file.exists() else []
    return result, calls, project


def test_missing_python_and_download_tools_are_installed_before_clone_and_venv(tmp_path):
    result, calls, project = run_installer(tmp_path, missing={"python3", "git", "curl"}, local=False)
    assert result.returncode == 0, result.stdout + result.stderr
    install = next(c for c in calls if c[0] == "apt-get" and "install" in c)
    assert {"python3", "python3-venv", "python3-pip", "git", "curl", "ca-certificates", "libstdc++6"} <= set(
        install
    )
    assert calls.index(install) < next(i for i, c in enumerate(calls) if c[0] == "git" and "clone" in c)
    assert any(c[:3] == ["python3", "-m", "venv"] for c in calls)
    assert (project / ".venv/bin/playerokhelper").exists()


def test_ready_system_does_not_require_root_or_run_apt_and_preserves_configuration(tmp_path):
    result, calls, project = run_installer(tmp_path, config={"uid": 1000}, missing={"sudo"})
    assert result.returncode == 0, result.stderr
    assert not any(c[0] in {"apt-get", "sudo"} for c in calls)
    assert (project / ".env").read_text() == "PRIVATE_CONFIGURATION=keep-me\n"
    assert "PRIVATE_CONFIGURATION" not in result.stdout + result.stderr
    assert any(c[:2] == ["playerokhelper", "setup"] and "--verify-telegram" in c for c in calls)


def test_unprivileged_install_uses_sudo_without_changing_installation_user(tmp_path):
    result, calls, _ = run_installer(tmp_path, config={"uid": 1000}, missing={"python3"})
    assert result.returncode == 0, result.stderr
    assert ["sudo", "-v"] in calls
    assert any(c[:2] == ["sudo", "env"] and "apt-get" in c for c in calls)
    assert not any(c[0] == "sudo" and "playerokhelper" in " ".join(c) for c in calls)


@pytest.mark.parametrize("failure", ["update", "install"])
def test_package_failure_stops_before_configuration_and_does_not_claim_success(tmp_path, failure):
    result, calls, project = run_installer(tmp_path, config={"apt_fail": failure}, missing={"python3"})
    assert result.returncode != 0
    assert not any(c[0] == "playerokhelper" for c in calls)
    assert "Готово." not in result.stdout
    assert (project / ".env").read_text() == "PRIVATE_CONFIGURATION=keep-me\n"


def test_missing_dependencies_without_root_or_sudo_has_clear_error(tmp_path):
    result, calls, _ = run_installer(tmp_path, config={"uid": 1000}, missing={"python3", "sudo"})
    assert result.returncode != 0
    assert "root" in result.stderr and "sudo" in result.stderr
    assert not any(c[0] == "apt-get" for c in calls)


def test_old_distro_python_is_not_silently_accepted_or_relinked(tmp_path):
    result, calls, _ = run_installer(tmp_path, config={"python": "3.10", "apt_python": "3.10"})
    assert result.returncode != 0
    assert "Ubuntu 24.04+" in result.stderr
    assert not any(c[0] == "playerokhelper" for c in calls)


def test_missing_venv_ensurepip_is_repaired_automatically(tmp_path):
    result, calls, _ = run_installer(tmp_path, config={"modules": False})
    assert result.returncode == 0, result.stderr
    assert any(c[0] == "apt-get" and "python3-venv" in c for c in calls)


def test_versioned_venv_package_is_used_for_an_already_selected_python(tmp_path):
    result, calls, _ = run_installer(tmp_path, config={"modules": False, "versioned_venv": True})
    assert result.returncode == 0, result.stderr
    assert any(c[0] == "apt-get" and "python3.12-venv" in c for c in calls)


def test_existing_environment_and_private_settings_are_retained_and_pip_repaired(tmp_path):
    result, calls, project = run_installer(tmp_path, existing=True, config={"pip_missing": True})
    assert result.returncode == 0, result.stderr
    assert not any(c[1:3] == ["-m", "venv"] for c in calls)
    assert ["python", "-m", "ensurepip", "--upgrade"] in calls
    assert (project / ".env").read_text() == "PRIVATE_CONFIGURATION=keep-me\n"


@pytest.mark.parametrize("missing", [set(), {"curl"}])
def test_documented_first_install_command_bootstraps_curl_and_runs_download(tmp_path, missing):
    result, calls, _ = run_installer(tmp_path, loader=True, config={"loader": True}, missing=missing)
    assert result.returncode == 0, result.stderr
    assert "LOADER_STARTED" in result.stdout
    installs = [c for c in calls if c[0] == "apt-get" and "install" in c]
    assert bool(installs) == ("curl" in missing)
    if installs:
        assert {"curl", "ca-certificates"} <= set(installs[0])


def test_documented_loader_stops_when_system_package_download_fails(tmp_path):
    result, calls, _ = run_installer(
        tmp_path, loader=True, config={"loader": True, "apt_fail": "update"}, missing={"curl"}
    )
    assert result.returncode != 0
    assert "LOADER_STARTED" not in result.stdout
    assert not any(c[0] == "curl" for c in calls)


def test_invalid_autostart_stops_before_package_mutations(tmp_path):
    result, calls, _ = run_installer(tmp_path, extra_env={"SHOPBOT_AUTOSTART": "bad"}, missing={"python3"})
    assert result.returncode != 0
    assert not any(c[0] == "apt-get" for c in calls)


def test_no_systemd_stops_before_secrets_or_packages(tmp_path):
    result, calls, _ = run_installer(tmp_path, extra_env={"SHOPBOT_AUTOSTART": "1"}, missing={"python3"})
    assert result.returncode != 0 and "systemd" in result.stderr
    assert not any(c[0] in {"apt-get", "playerokhelper"} for c in calls)


@pytest.mark.parametrize("command", ["setup", "telegram-check"])
def test_configuration_or_telegram_failure_does_not_install_service_or_claim_success(tmp_path, command):
    result, calls, _ = run_installer(tmp_path, config={command + "_fail": 1})
    assert result.returncode != 0
    assert not any(c[0] == "playerokhelper" and c[1] == "install-service" for c in calls)
    assert "Готово." not in result.stdout
