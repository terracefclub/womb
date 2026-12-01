"""Mutation check for the production lease driver: each mutant must make test_rehearsal_lease_driver.py fail.

Each mutant is applied to a private copy of infra/cloud and infra/nixos in a temporary directory; the checkout is
never modified. Run from the repository root: python3 -B infra/cloud/lease_driver_mutants.py [WORKERS, default 3]
Exit 0 only if every mutant is killed and the unmutated copy passes.
"""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parents[2]
DRIVER = "infra/cloud/rehearsal_lease_driver.py"
LEASE = "infra/cloud/rehearsal_lease.py"

MUTANTS = (
    ("G7 window refusal removed from the plan", DRIVER,
     "    if conflicts:\n        raise Refused(\"G7: the planned lease", "    if False:\n        raise Refused(\"G7: the planned lease"),
    ("G7 window not rechecked at arming", DRIVER,
     "        if conflicts:\n            raise Failed(\"G7: arming now", "        if False:\n            raise Failed(\"G7: arming now"),
    ("G7 at arming ignores the timer's cleanup tail", DRIVER,
     "utc(now + LEASE_SECONDS + TIMER_CLEANUP_SECONDS)", "utc(now + LEASE_SECONDS)"),
    ("two steps reordered: the timer armed after the foundation create", DRIVER,
     "            for current in run_steps(self.cfg):",
     "            for current in sorted(run_steps(self.cfg), key=lambda s: {\"1.1b\": \"1.2c\"}.get(s.id, s.id)):"),
    ("teardown skipped on an interrupt", DRIVER,
     "            verified = self.teardown()\n        except BaseException:",
     "            verified = True if self.interrupted else self.teardown()\n        except BaseException:"),
    ("teardown skipped after a failed step", DRIVER,
     "            verified = self.teardown()\n        except BaseException:",
     "            verified = True if failed else self.teardown()\n        except BaseException:"),
    ("signal handler raises on the first signal", DRIVER,
     "        if not self.teardown_running:\n            self.interrupted = True",
     "        if not self.teardown_running:\n            self.interrupted = True\n            raise KeyboardInterrupt"),
    ("second signal honoured", DRIVER,
     "        self.signals.append(signum)\n", "        self.signals.append(signum)\n        if len(self.signals) > 1:\n"
     "            raise KeyboardInterrupt\n"),
    ("disarm although cleanup did not verify absence", DRIVER,
     "        if code != 0:\n            self.finish_unverified(\"cleanup did not verify absence\")",
     "        if False:\n            self.finish_unverified(\"cleanup did not verify absence\")"),
    ("disarm without the independent inventory", DRIVER,
     "        if code != 0 or not self.guard(\"7.4-compare\", self.inventory_equal, False):", "        if False:"),
    ("final audit failure ignored", DRIVER, "        if not audit_result.get(\"pass\"):", "        if False:"),
    ("final audit ignores the writer units", DRIVER,
     "        facts[\"writerUnitsInactive\"] = self.units_stopped(unit_names(run), \"7.5-show\")",
     "        facts[\"writerUnitsInactive\"] = self.units_stopped(unit_names(run), \"7.5-show\") or True"),
    ("final audit ignores the absence receipt", DRIVER,
     "        facts[\"absence\"] = (absence.get(\"run\") == run", "        facts[\"absence\"] = True or (absence.get(\"run\") == run"),
    ("token deleted although the provider side is not verified", DRIVER,
     "        self.delete(SECRET_FILES + SECRET_DIRECTORIES)\n        self.state[\"kept\"] = list(RECOVERY_KEEP)",
     "        self.delete(SECRET_FILES + SECRET_DIRECTORIES + (TOKEN,))\n        self.state[\"kept\"] = list(RECOVERY_KEEP)"),
    ("deletion stops at the first error", DRIVER,
     "                self.state[\"deleteFailures\"].append(f\"{name}: {type(problem).__name__}\")", "                raise"),
    ("local clean-up ignored in the exit code", DRIVER, "        if not verified or self.problems:", "        if not verified:"),
    ("failed SFTP stop not noted", DRIVER,
     "            if code != 0:\n                self.problems.append(\"the throwaway SFTP",
     "            if False:\n                self.problems.append(\"the throwaway SFTP"),
    ("unit state read fails open", DRIVER,
     "        if outcome.code != 0 or not re.fullmatch(r\"[a-z-]+\", value):", "        if False:"),
    ("recovery text not printed before the closing writes", DRIVER,
     "            self.say(self.guard(\"recovery-text\", lambda: recovery_text(self.cfg, summary),\n"
     "                                minimal_recovery_text(self.cfg)), self.err)", "            pass"),
    ("one retry after a failed step", DRIVER,
     "                outcome = self.run_child(argv, bound, label=step.id, grace=step.grace)",
     "                outcome = self.run_child(argv, bound, label=step.id, grace=step.grace)\n"
     "                if outcome.code:\n                    outcome = self.run_child(argv, bound, label=step.id, grace=step.grace)"),
    ("every child bound x100", DRIVER, "        result = self.runner.run(argv, self.cfg.bound(bound),",
     "        result = self.runner.run(argv, self.cfg.bound(bound) * 100,"),
    ("cleanup bound x100", DRIVER, "[\"cleanup\", *creds], 420)", "[\"cleanup\", *creds], 42000)"),
    ("children inherit the whole environment", DRIVER, "                                 env=self.cfg.child_env(),",
     "                                 env=None,"),
    ("host-steps exit 3, a death by signal or no status not escalated", DRIVER,
     "                    if outcome.code not in HOST_VERIFIED or not outcome.gone:", "                    if False:"),
    ("plan digest ignores the steps", DRIVER,
     "(\"schema\", \"inputs\", \"steps\", \"teardown\", \"cost\")", "(\"schema\", \"inputs\", \"teardown\", \"cost\")"),
    ("plan digest ignores the teardown list", DRIVER,
     "(\"schema\", \"inputs\", \"steps\", \"teardown\", \"cost\")", "(\"schema\", \"inputs\", \"steps\", \"cost\")"),
    ("plan digest ignores the tools", DRIVER, "\"tools\": tools,", "\"tools\": {},"),
    ("preflight drift against the stated baseline dropped", DRIVER,
     "        if counts != self.cfg.expect_baseline:", "        if False:"),
    ("lease baseline not compared with the preflight", DRIVER,
     "        if manifest[\"baseline\"] != self.ctx[\"preflight_baseline\"]:", "        if False:"),
    ("person check skips the equal inventory", DRIVER,
     "    equal = code == 0 and self.guard(\"7.4-compare\", self.inventory_equal, False)", "    equal = True"),
    ("person check does not stop the SFTP endpoint", DRIVER,
     "    self.guard(\"7.2\", self.stop_sftp)\n    if not self.units_stopped(unit_names(self.cfg.run), \"resume-units\"):",
     "    if not self.units_stopped(unit_names(self.cfg.run), \"resume-units\"):"),
    ("root not refused", DRIVER, "    if running_as_root():\n        raise Refused(\"refusing to run as root:",
     "    if False:\n        raise Refused(\"refusing to run as root:"),
    ("G5 diagnostic-archive refusal removed", DRIVER, "\"diagnostic\" in str(", "\"diagnostic-never\" in str("),
    ("G5 archive provenance check removed", DRIVER,
     "    if archive != store / Path(expected).name", "    if False and archive != store / Path(expected).name"),
    ("G6 store validity check removed", DRIVER,
     "    if code:\n        missing = []\n        for role, path in labelled:", "    if False:\n        missing = []\n        for role, path in labelled:"),
    ("open lease pointer check removed", DRIVER,
     "        if entry.name.endswith(\".open\") and", "        if False and entry.name.endswith(\".open\") and"),
    ("own open pointer check removed", DRIVER,
     "    if os.path.lexists(root / (R.name + \".open\")) and not at_run:", "    if False:"),
    ("token copy may sit outside the run directory", DRIVER, "    if (token.parent != R or ", "    if (False or "),
    ("deletion follows a link out of the run directory", DRIVER,
     "    if os.path.realpath(path.parent) != str(path.parent):", "    if False:"),
    ("the token passed by value instead of by path", DRIVER,
     "    R, T = cfg.run_directory, str(cfg.credential_file)",
     "    R, T = cfg.run_directory, cfg.credential_file.read_text()"),
    ("binding refresher left running across the lock-taking boot step", DRIVER,
     "        elif not wanted:\n            self.stop_refresher()", "        elif False:\n            self.stop_refresher()"),
    ("binding refresh failure ignored", DRIVER,
     "            if code != 0:\n                self.refresh_failed = True",
     "            if False:\n                self.refresh_failed = True"),
    ("deadline guard removed", DRIVER, "                if bound < (step.min_bound or step.bound):",
     "                if False:"),
    ("availability check may write (a POST)", LEASE,
     "            body = self.request(endpoint + \"?\" + urlencode({**(query or {}), \"per_page\": 50, \"page\": page}))",
     "            body = self.request(endpoint + \"?\" + urlencode({**(query or {}), \"per_page\": 50, \"page\": page}), post={})"),
    ("availability ignores the location", LEASE,
     "        if entry[\"name\"] == location:\n            found.append(entry)", "        found.append(entry)"),
    ("availability accepts a location that is not offered", LEASE,
     "    if not found:\n        raise Rejected(\"server type not offered in location\")", "    if False:\n        pass"),
    ("availability accepts a location marked not available", LEASE,
     "    if found[0][\"available\"] is not True:", "    if False:"),
    ("availability accepts a truthy non-bool available", LEASE,
     "or type(entry.get(\"available\")) is not bool):", "or False):"),
    ("availability accepts a duplicate location entry", LEASE,
     "    if len(found) > 1:", "    if False:"),
    ("availability accepts locations that is not a list", LEASE,
     "    if not isinstance(entries, list):", "    if False:"),
    ("availability accepts an entry that is not a dict", LEASE,
     "        if (not isinstance(entry, dict) or not isinstance(entry.get(\"name\"), str)",
     "        if (False or not isinstance(entry.get(\"name\"), str)"),
    ("availability accepts a malformed location name", LEASE,
     "                or not re.fullmatch(LOCATION_PATTERN, entry[\"name\"]) or", "                or False or"),
    ("availability accepts a repeated server type row", LEASE,
     "    if len(types) != 1:", "    if len(types) < 1:"),
    ("availability reads datacenters again", LEASE,
     "    entries = row[\"locations\"]", "    api.listing(\"datacenters\")\n    entries = row[\"locations\"]"),
    ("availability drops the deprecation report", LEASE,
     "if source.get(\"deprecation\") is not None]", "if False]"),
    ("request rejection omits the status", LEASE,
     "f\"provider request failed (HTTP {int(error.code)}\"", "\"provider request failed (HTTP 400\""),
    ("request rejection accepts any error code text", LEASE,
     "re.fullmatch(r\"[a-z0-9_]{1,64}\", code)", "True"),
    ("request rejection ignores the error body size cap", LEASE,
     "                if size > ERROR_BODY_LIMIT:", "                if False:"),
    ("request rejection reads the error body without a deadline", LEASE,
     "                if time.monotonic() >= deadline:", "                if False:"),
    ("request rejection lets a recursion error escape", LEASE,
     "except (OSError, ValueError, KeyError, TypeError, RecursionError, AttributeError, http.client.HTTPException):",
     "except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):"),
    ("request rejection lets a truncated chunked body escape", LEASE,
     "except (OSError, ValueError, KeyError, TypeError, RecursionError, AttributeError, http.client.HTTPException):",
     "except (OSError, ValueError, KeyError, TypeError, RecursionError, AttributeError):"),
    ("request rejection falls back to read when there is no read1", LEASE,
     "error.read1(min(1024, ERROR_BODY_LIMIT + 1 - size))", "error.read(min(1024, ERROR_BODY_LIMIT + 1 - size))"),
    ("request rejection spins on an empty chunk", LEASE,
     "                if not chunk:\n                    break", "                if not chunk:\n                    continue"),
    ("request rejection echoes a code that contains the token", LEASE,
     " and token not in code and code not in token:", " and code not in token:"),
    ("request rejection echoes a code contained in the token", LEASE,
     " and token not in code and code not in token:", " and token not in code:"),

    ("tear ignores a child not verified gone in the problem list", DRIVER,
     "        if not outcome.gone:\n            self.problems.append(f\"{step_id}: its child",
     "        if False:\n            self.problems.append(f\"{step_id}: its child"),
    ("tear reports a child not verified gone as passed", DRIVER,
     "        good = outcome.code == 0 and outcome.gone", "        good = outcome.code == 0"),
    ("tear returns the exit code although the child is not verified gone", DRIVER,
     "        return outcome.code if outcome.gone else None", "        return outcome.code"),
    ("host-steps child not verified gone accepted", DRIVER,
     "                    if outcome.code not in HOST_VERIFIED or not outcome.gone:",
     "                    if outcome.code not in HOST_VERIFIED:"),
    ("leftover children not settled", DRIVER, "        if settle is not None and not self.guard(",
     "        if False and settle is not None and not self.guard("),
    ("a teardown child that raised reads as success", DRIVER,
     "                             Outcome(None, b\"\", None, False))\n        self.transcript(step_id",
     "                             Outcome(0, b\"\", None, True))\n        self.transcript(step_id"),
    ("finish's last net reads a raising teardown as verified", DRIVER,
     "            verified = False\n            self.problems.append(\"teardown raised unexpectedly\")",
     "            verified = True"),
    ("sudo not bound into the plan digest", DRIVER,
     "(\"python\", \"ssh_keygen\", \"nix\", \"nix_store\", \"sudo\",", "(\"python\", \"ssh_keygen\", \"nix\", \"nix_store\","),
    ("PATH directories not bound into the plan digest", DRIVER,
     "\"pathDirectories\": path_directories,", "\"pathDirectories\": {},"),
    ("plan records scaled bounds", DRIVER, "\"boundSeconds\": s.bound}", "\"boundSeconds\": cfg.bound(s.bound)}"),
    ("person check skips the writer units", DRIVER,
     "    if not self.units_stopped(unit_names(self.cfg.run), \"resume-units\"):", "    if False:"),
    ("pipe not drained while the child stops", DRIVER,
     "            gone = self.stop(process, grace, drain)", "            gone = self.stop(process, grace)"),
    ("signal handler writes output", DRIVER,
     "        if not self.teardown_running:\n            self.interrupted = True",
     "        self.say(\"signal\", self.err)\n        if not self.teardown_running:\n            self.interrupted = True"),
    ("children's working directory not pinned", DRIVER,
     "env=self.cfg.child_env(), cwd=str(self.R),", "env=self.cfg.child_env(),"),
    ("timer read inactive reported as unknown", DRIVER,
     "        elif read in (\"inactive\", \"failed\"):", "        elif False:"),
    ("timer always reported armed", DRIVER, "        if read == \"active\":", "        if True:"),
    ("recovery text not guarded", DRIVER,
     "            self.say(self.guard(\"recovery-text\", lambda: recovery_text(self.cfg, summary),\n"
     "                                minimal_recovery_text(self.cfg)), self.err)",
     "            self.say(recovery_text(self.cfg, summary), self.err)"),
    ("resume error after a lease reported as refused", DRIVER,
     "                if (Path(args.run_directory) / \"lease.json\").exists():\n                    print(f\"resume-teardown",
     "                if False:\n                    print(f\"resume-teardown"),
    ("permission denied from the group probe counted as gone", DRIVER,
     "        except OSError:\n            return None", "        except OSError:\n            return False"),
    ("unknown group counted as gone in the stop poll", DRIVER,
     "                if self.group_alive(pgid) is False:\n                    return True",
     "                if self.group_alive(pgid) is not True:\n                    return True"),
    ("the 1 s observation stage dropped", DRIVER,
     "((None, 1), (signal.SIGTERM, 3), (signal.SIGKILL, 5))", "((signal.SIGTERM, 3), (signal.SIGKILL, 5))"),
    ("the SIGTERM stage dropped", DRIVER,
     "((None, 1), (signal.SIGTERM, 3), (signal.SIGKILL, 5))", "((None, 1), (signal.SIGKILL, 5))"),
    ("the SIGKILL stage dropped", DRIVER,
     "((None, 1), (signal.SIGTERM, 3), (signal.SIGKILL, 5))", "((None, 1), (signal.SIGTERM, 3))"),
    ("the stop bound expiring reports gone", DRIVER,
     "                self.sleep(0.05)\n        return False\n\n    def abort_current",
     "                self.sleep(0.05)\n        return True\n\n    def abort_current"),
    ("no such group at the signal step reported as not gone", DRIVER,
     "                except ProcessLookupError:\n                    return True\n                except OSError:\n                    pass",
     "                except ProcessLookupError:\n                    return False\n                except OSError:\n                    pass"),
    ("PATH digest ignores an entry's target", DRIVER,
     "entries.append(f\"{name} {target} {info.st_size} {info.st_mtime_ns}\")",
     "entries.append(f\"{name} {info.st_size} {info.st_mtime_ns}\")"),
    ("PATH digest ignores an entry's size", DRIVER,
     "entries.append(f\"{name} {target} {info.st_size} {info.st_mtime_ns}\")",
     "entries.append(f\"{name} {target} {info.st_mtime_ns}\")"),
    ("PATH digest ignores an entry's mtime", DRIVER,
     "entries.append(f\"{name} {target} {info.st_size} {info.st_mtime_ns}\")",
     "entries.append(f\"{name} {target} {info.st_size}\")"),
    ("PATH digest ignores names", DRIVER,
     "entries.append(f\"{name} {target} {info.st_size} {info.st_mtime_ns}\")",
     "entries.append(f\"{target} {info.st_size} {info.st_mtime_ns}\")"),
    ("PATH digest of a store directory is a constant", DRIVER,
     "        return {\"real\": real}\n    entries = []", "        return {\"real\": \"store\"}\n    entries = []"),
    ("--unit-path accepts a missing directory", DRIVER,
     "Path(p).is_absolute() and Path(p).is_dir() for p in cfg.unit_path", "Path(p).is_absolute() for p in cfg.unit_path"),
    ("timer wording reads the service instead of the timer", DRIVER,
     "        unit = timer_units(self.cfg.run)[0]", "        unit = timer_units(self.cfg.run)[1]"),
    ("a refresher that raises counts as a good refresh", DRIVER,
     "                code = None\n            self.refreshes", "                code = 0\n            self.refreshes"),
    ("main net prints no recovery text when the full one fails", DRIVER,
     "                    text = minimal_recovery_text(cfg)", "                    text = \"\""),
    ("a child alive after SIGTERM and SIGKILL reported gone", DRIVER,
     "            if process.poll() is None:\n                return False\n        # The child is gone;",
     "            if process.poll() is None:\n                return True\n        # The child is gone;"),
    ("store prefix check without the trailing slash (directories)", DRIVER,
     "    if real.startswith(os.path.realpath(store_dir) + \"/\"):", "    if real.startswith(os.path.realpath(store_dir)):"),
    ("an unreadable tool accepted without the ownership check", DRIVER,
     "    if not root_only(info):\n        raise Refused(f\"tool {path} cannot be read, and {real}",
     "    if False:\n        raise Refused(f\"tool {path} cannot be read, and {real}"),
    ("an unreadable tool accepted without checking its directories", DRIVER,
     "        if not root_only(file_status(directory)):", "        if False:"),
    ("group or other write ignored for an unreadable tool", DRIVER,
     "    return info.st_uid == 0 and not info.st_mode & 0o022", "    return info.st_uid == 0"),
    ("an unreadable tool bound without its inode", DRIVER,
     "\"inode\": info.st_ino, ", ""),
    ("an unreadable tool bound without its modification time", DRIVER,
     ", \"mtimeNs\": info.st_mtime_ns}", "}"),
    ("any tool hashed or bound by attributes alike: every unreadable file accepted", DRIVER,
     "        return {\"path\": str(path), \"real\": real, \"attributes\": attributes_of(path, real)}",
     "        return {\"path\": str(path), \"real\": real}"),
    ("an unreadable tool's directories: only the direct parent checked", DRIVER,
     "    for directory in (parent, *parent.parents):", "    for directory in (parent,):"),
    ("other-write ignored for an unreadable tool", DRIVER,
     "    return info.st_uid == 0 and not info.st_mode & 0o022", "    return info.st_uid == 0 and not info.st_mode & 0o020"),
    ("any OSError selects the attribute form", DRIVER, "    except PermissionError:\n        return {\"path\": str(path), \"real\": real, \"attributes\"",
     "    except OSError:\n        return {\"path\": str(path), \"real\": real, \"attributes\""),
    ("the refusal does not name the changed tool", DRIVER, "                          + changed_tools(approved, current))", ")"),
    ("a G6 refusal without the missing paths", DRIVER,
     "            if single:\n                missing.append(f\"{role} {path}\")", "            if False:\n                pass"),
    ("--nix-store named by its resolved path", DRIVER, '    if Path(cfg.nix_store).name != "nix-store":',
     '    if Path(os.path.realpath(cfg.nix_store)).name != "nix-store":'),
    ("the single G6 checks run with nix, not nix-store", DRIVER,
     '            single, _ = runner.run([cfg.nix_store, "--check-validity", path]',
     '            single, _ = runner.run([cfg.nix, "--check-validity", path]'),
    ("G6 passes when every single check passes", DRIVER,
     '        raise Refused("G6: prestaged store paths missing or not valid on this machine',
     '        if missing: raise Refused("G6: prestaged store paths missing or not valid on this machine'),
    ("--nix-store accepted under another name", DRIVER, '    if Path(cfg.nix_store).name != "nix-store":', "    if False:"),
    ("children without XDG_RUNTIME_DIR", DRIVER, '            env["XDG_RUNTIME_DIR"] = user_runtime_dir()', "            pass"),
    ("the plan does not check the user's runtime directory", DRIVER, "    runtime = user_runtime_dir()\n",
     '    runtime = "/run/user/unchecked"\n'),
    ("a runtime directory of another user accepted", DRIVER, "info.st_uid != os.getuid() or info.st_mode & 0o077",
     "info.st_mode & 0o077"),
    ("a runtime directory open to others accepted", DRIVER, "info.st_uid != os.getuid() or info.st_mode & 0o077",
     "info.st_uid != os.getuid()"),
    ("a listing that failed reported as loaded units", DRIVER, "        if code:\n            first = (text.strip()",
     "        if False:\n            first = (text.strip()"),
    ("loaded units not named", DRIVER, '            raise Refused(f"builder not idle: {where} units of a lease are loaded: {names}")',
     '            raise Refused(f"builder not idle: {where} units of a lease are loaded")'),
    ("the runtime directory's mode: only the other bits checked", DRIVER, "info.st_uid != os.getuid() or info.st_mode & 0o077",
     "info.st_uid != os.getuid() or info.st_mode & 0o007"),
    ("the runtime directory's mode: only the group bits checked", DRIVER, "info.st_uid != os.getuid() or info.st_mode & 0o077",
     "info.st_uid != os.getuid() or info.st_mode & 0o070"),
    ("the failed listing's first line not capped", DRIVER, '[0][:200]', "[0]"),
    ("teardown prints a constant instead of the refusal", DRIVER, "            self.say(str(refusal), self.err)",
     '            self.say("units of a lease remain loaded on this machine", self.err)'),
    ("store prefix check without the trailing slash (tools)", DRIVER,
     "    store = os.path.realpath(store_dir) + \"/\"", "    store = os.path.realpath(store_dir)"),

    ("foundation preview without the source digest", DRIVER,
     '["preview", "foundation", *creds, "--source-sha", "{source_sha}"]', '["preview", "foundation", *creds]'),
    ("cohort preview without the source digest", DRIVER,
     '["preview", PHASE, *creds, "--source-sha", "{source_sha}"]', '["preview", PHASE, *creds]'),
    ("the source digest not put in the step context", DRIVER,
     'self.ctx.update(source_sha=plan["inputs"]["sourceSha256"], ', "self.ctx.update("),
    ("stop of units that are not loaded judged by the stop's exit code", DRIVER,
     "            good = outcome.gone and verified", "            good = outcome.code == 0 and outcome.gone"),
    ("a stop child not verified gone passes when the units read inactive", DRIVER,
     "            good = outcome.gone and verified", "            good = verified"),
    ("the writer units not read after the stop", DRIVER,
     '            read.append(self.units_stopped(units, "7.1-show"))', "            read.append(True)"),
    ("only the first writer unit read after the stop", DRIVER,
     'read.append(self.units_stopped(units, "7.1-show"))', 'read.append(self.units_stopped(units[:1], "7.1-show"))'),
    ("units not verified inactive after the stop continue to cleanup", DRIVER,
     "        units_ok = bool(read and read[-1])", "        units_ok = True"),
    ("the final audit not written to the step log", DRIVER,
     "        self.log(f\"7.5 {'passed' if facts['pass'] else 'failed'} final audit\")\n", ""),
    ("the SSH wait accepts a failed login (exit 255)", DRIVER,
     "timeout=30).returncode == 0:", "timeout=30).returncode in (0, 255):"),
    ("the SSH wait attempts without spacing", DRIVER,
     "        sleep(max(0.0, SSH_INTERVAL - (monotonic() - began)))", "        sleep(0)"),
    ("the SSH attempt spacing shortened to 1 s", DRIVER, "SSH_INTERVAL = 7 ", "SSH_INTERVAL = 1 "),
    ("the SSH wait does not need the pin", DRIVER,
     '    rescue_install.require((root / lease_host_steps.KNOWN_HOSTS).is_file(), "the installed host key is not pinned")\n',
     ""),
    ("the SSH wait does not check the host key", "infra/nixos/lease_host_steps.py",
     '"-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",', '"-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",'),
    ("the SSH wait before the pin", DRIVER,
     "            for current in run_steps(self.cfg):",
     "            for current in sorted(run_steps(self.cfg), key=lambda s: {\"1.7b\": \"1.7a0\"}.get(s.id, s.id)):"),
    ("the kexec archive passed unresolved", DRIVER,
     "    archive = os.path.realpath(cfg.kexec_archive) if cfg.kexec_archive else \"\"",
     "    archive = str(cfg.kexec_archive)"),
    ("--rclone not checked against the SFTP helper's pattern", DRIVER,
     "    if not rehearsal_sftp.RCLONE.fullmatch(str(cfg.rclone)):", "    if False:"),
    ("bare command names not checked on the child path", DRIVER, "    if absent:\n", "    if False:\n"),
    ("one bare command name dropped from the check", DRIVER,
     'CHILD_COMMANDS = ("sudo", "ssh", "ssh-keygen", "nix", "bash", "curl")',
     'CHILD_COMMANDS = ("sudo", "ssh", "ssh-keygen", "nix", "bash")'),
    ("a run directory reached through a link accepted", DRIVER,
     "    if os.path.realpath(cfg.run_directory) != str(cfg.run_directory):", "    if False:"),
)
TESTS = ("infra/cloud/test_rehearsal_lease_driver.py", "infra/cloud/test_rehearsal_lease.py")


def copy_tree(target):
    for part in ("infra/cloud", "infra/nixos"):
        shutil.copytree(ROOT / part, target / part, ignore=shutil.ignore_patterns("node_modules", "__pycache__"))


def passes(tree):
    for test in TESTS:
        try:
            result = subprocess.run([sys.executable, "-B", str(tree / test)], cwd=tree, capture_output=True, timeout=600)
        except subprocess.TimeoutExpired:
            return False  # a mutant that hangs the tests is caught
        if result.returncode:
            return False
    return True


def check(name, index, title, path, old, new):
    tree = Path(name) / f"m{index}"
    shutil.copytree(Path(name) / "base", tree)
    try:
        source = (tree / path).read_text()
        if source.count(old) != 1:
            return f"NOT APPLIED {index:2d}. {title} (pattern not found exactly once)", False
        (tree / path).write_text(source.replace(old, new))
        killed = not passes(tree)
        return f"{'killed  ' if killed else 'SURVIVED'} {index:2d}. {title}", killed
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def main():
    workers = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    with tempfile.TemporaryDirectory(prefix="lease-mutants-") as name:
        base = Path(name) / "base"
        copy_tree(base)
        if not passes(base):
            print("UNMUTATED COPY FAILS: fix the tests first", flush=True)
            return 1
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(check, name, index, *mutant) for index, mutant in enumerate(MUTANTS, 1)]
            results = [future.result() for future in futures]
        for line, _ in results:
            print(line, flush=True)
        killed = sum(1 for _, ok in results if ok)
        print(f"{killed} of {len(MUTANTS)} mutants killed", flush=True)
        return 0 if killed == len(MUTANTS) else 1


if __name__ == "__main__":
    sys.exit(main())
