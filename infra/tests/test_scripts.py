"""Scenario: Scripts are safe to run / Scenario: Teardown is complete.

Every test runs the real script under a PATH of stub binaries:
  * setup.sh --dry-run: the aws/cdk/npx/ssh/scp stubs FAIL THE TEST if
    invoked at all (zero AWS calls is a hard requirement).
  * teardown.sh --dry-run: the aws stub answers read-only verbs from
    fixtures and fails the test on any mutating verb.
Plus shellcheck over every script and the account-literal scan wrapper.
"""

import os
import pathlib
import re
import shlex
import stat
import subprocess

import pytest

INFRA = pathlib.Path(__file__).parents[1]
SCRIPTS = INFRA / "scripts"
FIXTURES = pathlib.Path(__file__).parent / "fixtures"
# CC directive A: the only sanctioned 12-digit literal lives in
# tests/fixtures/; everything here derives from it at runtime.
PLACEHOLDER = (FIXTURES / "placeholder-account.txt").read_text().strip()
OTHER_ACCOUNT = "9" * 12

FAIL_STUB = """#!/usr/bin/env bash
echo "STUB-VIOLATION: {name} invoked with: $*" >&2
exit 97
"""

READONLY_AWS_STUB = f"""#!/usr/bin/env bash
joined="$*"
case "$joined" in
  *delete-*|*detach-*|*create-*|*revoke-*|*modify-*|*terminate-*|*attach-*|*put-*|*stop-*|*run-instances*)
    echo "STUB-VIOLATION: mutating aws call: $joined" >&2; exit 97 ;;
  *"sts get-caller-identity"*Account*) echo "{PLACEHOLDER}"; exit 0 ;;
  *cloudformation*describe-stacks*DenyPolicyArn*) echo "arn:aws:iam::{PLACEHOLDER}:policy/H2G-deny-STUB"; exit 0 ;;
  *cloudformation*describe-stacks*GatewayRoleName*) echo "H2Proxy-GatewayRole-STUB"; exit 0 ;;
  *cloudformation*describe-stacks*) echo "stub-output-value"; exit 0 ;;
  *iam*list-attached-role-policies*) echo ""; exit 0 ;;
  *iam*list-attached-user-policies*) echo ""; exit 0 ;;
  *iam*list-access-keys*) echo "${{H2_STUB_ACCESS_KEYS:-}}"; exit 0 ;;
  *ec2*describe-snapshots*) echo "snap-0123456789abcdef0"; exit 0 ;;
  *ec2*describe-volumes*) echo ""; exit 0 ;;
  *ec2*describe-instances*) echo "i-0123456789abcdef0"; exit 0 ;;
  *logs*describe-log-groups*) echo "/harness2-eval/flow-logs"; exit 0 ;;
  *resourcegroupstaggingapi*get-resources*) echo ""; exit 0 ;;
  *) echo "STUB-VIOLATION: unexpected aws call: $joined" >&2; exit 97 ;;
esac
"""

# Happy-path stub for non-dry-run setup tests: sts answers with the
# placeholder account; everything else succeeds silently.
OK_STUB = (
    "#!/usr/bin/env bash\n"
    f'case "$*" in *"sts get-caller-identity"*Account*) echo {PLACEHOLDER};;'
    f" *\"sts get-caller-identity\"*Arn*) echo arn:aws:iam::{PLACEHOLDER}:user/stub;;"
    " *) echo stub-ok;; esac\nexit 0\n"
)


def make_ok_stub_dir(tmp_path) -> pathlib.Path:
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    for name in ("aws", "cdk", "npx", "ssh", "scp"):
        p = stub_dir / name
        p.write_text(OK_STUB)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return stub_dir


def make_stub_dir(tmp_path, aws_stub: str) -> pathlib.Path:
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    for name in ("cdk", "npx", "ssh", "scp", "dig"):
        p = stub_dir / name
        p.write_text(FAIL_STUB.format(name=name))
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    aws = stub_dir / "aws"
    aws.write_text(aws_stub)
    aws.chmod(aws.stat().st_mode | stat.S_IEXEC)
    return stub_dir


def run_script(script, args, stub_dir, extra_env=None, stdin=""):
    env = {
        "PATH": f"{stub_dir}:/usr/bin:/bin",
        "HOME": os.environ.get("HOME", "/root"),
    }
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(script), *args],
        env=env,
        capture_output=True,
        text=True,
        input=stdin,
        timeout=60,
    )


# ---- setup.sh --dry-run: ZERO AWS calls -----------------------------------------

def test_setup_dry_run_zero_aws_calls(tmp_path):
    stub = make_stub_dir(tmp_path, FAIL_STUB.format(name="aws"))
    r = run_script(SCRIPTS / "setup.sh", ["--dry-run", "--state", str(tmp_path / "st")], stub)
    assert r.returncode == 0, r.stderr
    assert "STUB-VIOLATION" not in r.stderr, f"dry-run touched a binary it must not: {r.stderr}"
    assert "[dry-run]" in r.stdout


def test_setup_dry_run_prints_full_plan(tmp_path):
    stub = make_stub_dir(tmp_path, FAIL_STUB.format(name="aws"))
    r = run_script(SCRIPTS / "setup.sh", ["--dry-run", "--state", str(tmp_path / "st")], stub)
    for marker in (
        "cdk deploy",
        "instance-status-ok",
        "cloud-init.disabled",
        "modify-instance-metadata-options",
        "revoke-security-group-ingress",
        "smoke-isolation",
        "create-snapshot",
        "baseline-clean",
    ):
        assert marker in r.stdout, f"dry-run plan missing: {marker}"


def test_setup_smoke_order_pre_bootstrap_then_full_closed(tmp_path):
    # Regression (first live deploy, 2026-12-17): the first closed-phase
    # smoke run happens before the eval user / bwrap / h2-jail exist, so it
    # must be --pre-bootstrap. A FULL closed-phase run must follow the
    # guest bootstrap.
    stub = make_stub_dir(tmp_path, FAIL_STUB.format(name="aws"))
    r = run_script(SCRIPTS / "setup.sh", ["--dry-run", "--state", str(tmp_path / "st")], stub)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    smoke_idx = [i for i, l in enumerate(lines) if "smoke-isolation.sh --phase" in l]
    smoke = [lines[i] for i in smoke_idx]
    assert "--phase closed --pre-bootstrap" in smoke[0]
    assert "--phase setup" in smoke[1]
    assert smoke[2].rstrip().endswith("--phase closed")
    boot_idx = next(i for i, l in enumerate(lines) if "bash /tmp/h2-guest/guest-bootstrap.sh" in l)
    assert smoke_idx[0] < boot_idx < smoke_idx[2]



def test_setup_dry_run_does_not_write_state(tmp_path):
    stub = make_stub_dir(tmp_path, FAIL_STUB.format(name="aws"))
    state = tmp_path / "st"
    r = run_script(SCRIPTS / "setup.sh", ["--dry-run", "--state", str(state)], stub)
    assert r.returncode == 0
    assert state.read_text() == "", "dry-run must not mark steps done"


def test_setup_rejects_bad_account(tmp_path):
    stub = make_stub_dir(tmp_path, FAIL_STUB.format(name="aws"))
    r = run_script(
        SCRIPTS / "setup.sh",
        ["--dry-run", "--account", "12345", "--state", str(tmp_path / "st")],
        stub,
    )
    assert r.returncode != 0
    assert "12-digit" in r.stderr


def test_setup_aborts_on_smoke_failure(tmp_path):
    # Non-dry-run with full stubs; H2_TEST_FORCE_SMOKE_FAIL simulates a
    # failing isolation smoke test. setup.sh must die and NOT mark the
    # smoke step (or later steps) done.
    stub_dir = make_ok_stub_dir(tmp_path)
    state = tmp_path / "st"
    r = run_script(
        SCRIPTS / "setup.sh",
        ["--state", str(state)],
        stub_dir,
        extra_env={
            "H2_TEST_FORCE_SMOKE_FAIL": "1",
            "H2_SETUP_ASSUME_YES": PLACEHOLDER,
        },
    )
    assert r.returncode != 0
    assert "smoke test FAILED" in r.stderr
    done = state.read_text()
    assert "smoke-closed" not in done
    assert "guest-bootstrap" not in done
    assert "snapshot-baseline" not in done


def test_setup_resume_skips_done_steps(tmp_path):
    stub = make_stub_dir(tmp_path, FAIL_STUB.format(name="aws"))
    state = tmp_path / "st"
    state.write_text("deploy\nwait-instances\n")
    r = run_script(SCRIPTS / "setup.sh", ["--dry-run", "--state", str(state)], stub)
    assert r.returncode == 0
    assert "step deploy: already done, skipping" in r.stdout
    assert "step wait-instances: already done, skipping" in r.stdout
    assert "step harden\n" in r.stdout or "== step harden" in r.stdout


def test_setup_typed_confirmation_mismatch_aborts(tmp_path):
    stub_dir = make_ok_stub_dir(tmp_path)
    r = run_script(
        SCRIPTS / "setup.sh",
        ["--state", str(tmp_path / "st")],
        stub_dir,
        stdin=OTHER_ACCOUNT + "\n",
    )
    assert r.returncode != 0
    assert "does not match" in r.stderr


# ---- teardown.sh --dry-run: read-only only ----------------------------------------

def test_teardown_dry_run_read_only(tmp_path):
    stub = make_stub_dir(tmp_path, READONLY_AWS_STUB)
    r = run_script(SCRIPTS / "teardown.sh", ["--dry-run"], stub)
    assert r.returncode == 0, r.stderr
    assert "STUB-VIOLATION" not in r.stderr


def test_teardown_dry_run_lists_deletions(tmp_path):
    stub = make_stub_dir(tmp_path, READONLY_AWS_STUB)
    r = run_script(SCRIPTS / "teardown.sh", ["--dry-run"], stub)
    assert "cdk destroy" in r.stdout
    assert "delete-snapshot" in r.stdout      # fixture snapshot listed for deletion
    assert "delete-log-group" in r.stdout     # fixture log group listed
    assert "manual leftovers" in r.stdout


def test_teardown_k4_aborts_on_leftover_access_key(tmp_path):
    stub = make_stub_dir(tmp_path, READONLY_AWS_STUB)
    r = run_script(
        SCRIPTS / "teardown.sh",
        ["--dry-run", "--credential-mode", "key"],
        stub,
        extra_env={"H2_STUB_ACCESS_KEYS": "AKIASTUBSTUBSTUBSTUB"},
    )
    assert r.returncode != 0
    assert "K4 FAILED" in r.stderr


def test_teardown_k4_passes_with_no_keys(tmp_path):
    stub = make_stub_dir(tmp_path, READONLY_AWS_STUB)
    r = run_script(SCRIPTS / "teardown.sh", ["--dry-run", "--credential-mode", "key"], stub)
    assert r.returncode == 0, r.stderr
    assert "K4 OK" in r.stdout


# ---- run-arm.sh / restore-snapshot.sh dry-runs -------------------------------------

def test_run_arm_dry_run(tmp_path):
    stub = make_stub_dir(tmp_path, READONLY_AWS_STUB)
    r = run_script(SCRIPTS / "run-arm.sh", ["--dry-run", "--run-id", "1"], stub)
    assert r.returncode == 0, r.stderr
    assert "STUB-VIOLATION" not in r.stderr
    out = r.stdout
    # Order: snapshot BEFORE key generation; disarm closes+wipes+deletes.
    assert out.index("pre-run-1") < out.index("/key/generate")
    assert "/key/delete" in out
    assert "keys.env" in out
    assert "h2-egress closed" in out or "h2-egress\\ closed" in out.replace("'", "")


def test_run_arm_requires_run_id(tmp_path):
    stub = make_stub_dir(tmp_path, READONLY_AWS_STUB)
    r = run_script(SCRIPTS / "run-arm.sh", ["--dry-run"], stub)
    assert r.returncode != 0
    assert "--run-id" in r.stderr


def test_restore_snapshot_dry_run(tmp_path):
    stub = make_stub_dir(tmp_path, READONLY_AWS_STUB)
    r = run_script(
        SCRIPTS / "restore-snapshot.sh", ["--dry-run", "--snapshot", "baseline-clean"], stub
    )
    assert r.returncode == 0, r.stderr
    assert "create-replace-root-volume-task" in r.stdout
    assert "--delete-replaced-root-volume" in r.stdout


def test_remote_ssh_argv_keeps_ssh_options_out_of_proxycommand(tmp_path):
    # Regression (first live deploy, 2026-12-17): StrictHostKeyChecking was
    # inside the ProxyCommand string, so `aws ec2-instance-connect
    # open-tunnel` got it and failed with "Unknown options". Capture the
    # real argv that remote() hands to ssh and check each arg's shape.
    argv_file = tmp_path / "argv"
    stub = tmp_path / "ssh"
    stub.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > {argv_file}\n')
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    script = (
        f'source {SCRIPTS / "lib" / "common.sh"}; '
        'SSH_KEY=/k; remote eice-123 10.99.0.70 true'
    )
    r = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    args = argv_file.read_text().splitlines()
    proxy = [a for a in args if a.startswith("-oProxyCommand=")]
    assert len(proxy) == 1
    assert proxy[0].endswith("--remote-port 22")
    assert " -o" not in proxy[0]
    assert "-oStrictHostKeyChecking=accept-new" in args
    assert args[-3:] == ["ubuntu@10.99.0.70", "--", "true"]


# ---- shellcheck over every script ----------------------------------------------------

ALL_SCRIPTS = sorted(
    [
        *SCRIPTS.glob("*.sh"),
        SCRIPTS / "lib" / "common.sh",
        *(SCRIPTS / "guest").glob("*.sh"),
        SCRIPTS / "guest" / "h2-jail",
        *(SCRIPTS / "proxy").glob("*.sh"),
        SCRIPTS / "proxy" / "h2-egress",
        *(INFRA / "dev").glob("*.sh"),
    ]
)


def test_scripts_inventory_complete():
    # If someone adds a script, it must land in the shellcheck sweep.
    assert len(ALL_SCRIPTS) >= 16


@pytest.mark.parametrize("script", ALL_SCRIPTS, ids=lambda p: str(p.relative_to(INFRA)))
def test_shellcheck(script):
    shellcheck = INFRA / ".venv" / "bin" / "shellcheck"
    r = subprocess.run(
        [str(shellcheck), "-x", str(script)],
        capture_output=True,
        text=True,
        cwd=str(script.parent),
    )
    assert r.returncode == 0, r.stdout + r.stderr


# ---- account-literal scan (CC directive A) + self-test --------------------------------

def test_check_no_account_ids_passes_on_tree():
    r = subprocess.run(
        ["bash", str(INFRA / "dev" / "check-no-account-ids.sh"), str(INFRA)],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_check_no_account_ids_self_test():
    r = subprocess.run(
        ["bash", str(INFRA / "dev" / "check-no-account-ids.sh"), "--self-test"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "self-test passed" in r.stdout


def test_check_no_account_ids_catches_planted_literal(tmp_path):
    (tmp_path / "planted.py").write_text(f'ACCOUNT = "{"21" * 6}"\n')
    r = subprocess.run(
        ["bash", str(INFRA / "dev" / "check-no-account-ids.sh"), str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1
    assert "planted.py" in r.stdout


def _proxy_code(fake_out, fake_rc):
    """Run smoke-isolation's proxy_code() against a fake curl."""
    src = (INFRA / "scripts/guest/smoke-isolation.sh").read_text()
    m = re.search(r"^proxy_code\(\) \{.*?^\}\n", src, re.S | re.M)
    assert m, "proxy_code() not found"
    script = (
        'set -euo pipefail\nPROXY=http://p:3128\n'
        f'run_as() {{ printf %s {shlex.quote(fake_out)}; return {fake_rc}; }}\n'
        + m.group(0) + 'proxy_code ubuntu https://x/\n'
    )
    return subprocess.run(["bash", "-c", script], capture_output=True,
                          text=True, check=True).stdout.strip()


@pytest.mark.parametrize("out,rc,want", [
    ("000 403", 56, "403"),   # squid denied the CONNECT (curl rc 56)
    ("000 000", 7, "000"),    # nothing answered
    ("200 200", 0, "200"),    # allowed through the tunnel
    ("403 000", 22, "403"),   # plain-http deny
    ("", 7, "000"),           # curl printed nothing
])
def test_proxy_code_prints_one_code(out, rc, want):
    got = _proxy_code(out, rc)
    assert got == want and len(got) == 3


def test_setup_passes_allowlisted_apt_mirror_to_guest(tmp_path):
    # Regression (live deploy, 2026-12-17): the guest has no DNS at first
    # boot, so cloud-init leaves archive.ubuntu.com, which the setup
    # allowlist doesn't carry; apt got 403 from squid.
    stub = make_stub_dir(tmp_path, FAIL_STUB.format(name="aws"))
    r = run_script(SCRIPTS / "setup.sh", ["--dry-run", "--state", str(tmp_path / "st")], stub)
    assert r.returncode == 0, r.stderr
    allowed = [l.strip() for l in (SCRIPTS / "proxy/allow-setup-http80.txt").read_text().splitlines()
               if l.strip() and not l.startswith("#") and l.strip() != "security.ubuntu.com"]
    boot = next(l for l in r.stdout.splitlines() if "guest-bootstrap.sh" in l and "bash" in l)
    assert f"H2_APT_MIRROR={allowed[0]}" in boot


def test_guest_bootstrap_mirror_rewrite(tmp_path):
    src = (SCRIPTS / "guest/guest-bootstrap.sh").read_text()
    m = re.search(r'sed -i -E "(s#.*?#g)" "\$f"', src)
    assert m, "mirror rewrite not found"
    expr = m.group(1).replace("\\\\", "\\").replace("${H2_APT_MIRROR}", "us-east-1.ec2.archive.ubuntu.com")
    f = tmp_path / "ubuntu.sources"
    f.write_text("URIs: http://archive.ubuntu.com/ubuntu\nURIs: http://security.ubuntu.com/ubuntu\n"
                 "URIs: http://eu-west-1.ec2.archive.ubuntu.com/ubuntu\n")
    subprocess.run(["sed", "-i", "-E", expr, str(f)], check=True)
    assert f.read_text() == ("URIs: http://us-east-1.ec2.archive.ubuntu.com/ubuntu\n"
                             "URIs: http://security.ubuntu.com/ubuntu\n"
                             "URIs: http://us-east-1.ec2.archive.ubuntu.com/ubuntu\n")


def test_bwrap_apparmor_profile_is_ubuntu_verbatim():
    # The vendored profile must stay byte-identical to Ubuntu's
    # bwrap-userns-restrict (apparmor-profiles 4.0.1really4.0.1-0ubuntu0.24.04.9)
    # below its comment header.
    import hashlib
    text = (SCRIPTS / "guest/apparmor-bwrap-userns-restrict").read_text()
    body = text[text.index("# This profile allows almost everything"):]
    assert hashlib.sha256(body.encode()).hexdigest() == (
        "11d39094f044f0cda0febb3ad517b830301da6b2ce929664af09ee9e4dd264f9")
    assert "audit deny capability," in body


def test_smoke_deny_checks_require_squid_403():
    src = (SCRIPTS / "guest/smoke-isolation.sh").read_text()
    assert "'^(403|000)$'" not in src
    assert src.count("'^403$'") >= 6
