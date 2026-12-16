"""OpenCode 1.18.31 research harness with native author-editable assets."""

import json
import shutil
import subprocess
from pathlib import Path

from nmc import AGENT_FILE, AGENT_NAME, NMCLiteratureBusiness, gepa_harness, skill_path
from service import RULE, ResearchBusiness

MANAGED_TOOL = "project/.opencode/tools/battery_lookup.ts"
REQUIRED = {RULE, AGENT_FILE}
SANDBOX = Path("/usr/bin/sandbox-exec")


def native_harness():
    files, resources = gepa_harness()
    config = json.loads(files[AGENT_FILE])
    agent = config["agent"][AGENT_NAME]
    agent.update(description="Verify published NMC measurement claims.", steps=10)
    files[AGENT_FILE] = json.dumps(config, indent=2) + "\n"
    files[MANAGED_TOOL] = NMCLiteratureBusiness.tool_file.read_text()
    resources.extend([
        {"component": "agent_definitions", "path": AGENT_FILE, "selector": ["agent", AGENT_NAME, "description"]},
        {"component": "execution_policy", "path": AGENT_FILE, "selector": ["agent", AGENT_NAME, "steps"]},
        {"component": "custom_tools", "path": MANAGED_TOOL, "selector": []},
    ])
    return files, resources


def candidate_assets(files):
    for name in files:
        if name in REQUIRED:
            continue
        path = Path(name)
        if path.match("skills/*/SKILL.md") and len(path.parts) == 3:
            yield name, skill_path(path.parent.name), "skill"
            continue
        if path.parts[:2] != ("project", ".opencode"):
            raise ValueError(f"Unsupported native research asset: {name}")
        directory = path.parts[2]
        if directory == "skills" and path.match("skills/*/SKILL.md") and len(path.parts) == 5:
            yield name, skill_path(path.parent.name), "skill"
        elif len(path.parts) == 4 and directory in {"agent", "agents"} and path.suffix == ".md":
            yield name, f"{directory}/{path.name}", "agent"
        elif len(path.parts) == 4 and directory in {"tool", "tools", "plugin", "plugins"} and path.suffix in {".ts", ".js"}:
            yield name, f"{directory}/{path.name}", "tool" if directory in {"tool", "tools"} else "hook"
        else:
            raise ValueError(f"Unsupported native research asset: {name}")


class NativeNMCBusiness(NMCLiteratureBusiness):
    gateway_timeout = 110
    agent_timeout = 240

    def check_harness_files(self, files):
        if not REQUIRED <= files.keys():
            raise ValueError("The native research harness needs its rules and primary Agent configuration")
        loaded = set()
        for _, destination, kind in candidate_assets(files):
            identity = kind, Path(destination).stem if kind != "skill" else Path(destination).parent.name
            if identity in loaded or identity == ("agent", AGENT_NAME):
                raise ValueError(f"Duplicate native {kind} identity: {identity[1]}")
            loaded.add(identity)

    def configure_harness(self, native, config_dir):
        (config_dir / ".gitignore").write_text("node_modules\n")
        names = [item.relative_to(native).as_posix() for item in sorted(native.rglob("*")) if item.is_file()]
        config = json.loads((native / AGENT_FILE).read_bytes())
        config["agent"][AGENT_NAME]["mode"] = "primary"
        permission = {"*": "deny", "skill": "allow"}
        subagents = {}
        for path, destination, kind in candidate_assets(names):
            target = config_dir / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(native / path, target)
            if kind == "tool":
                permission[target.stem] = "allow"
            elif kind == "agent":
                subagents[target.stem] = "allow"
        if subagents:
            permission["task"] = {"*": "deny", **subagents}
        if (config_dir / "skills").is_dir():
            config["skills"] = {"paths": [str(config_dir / "skills")]}
        config["permission"] = permission
        return config, ["--agent", AGENT_NAME]

    def install_tools(self, config_dir):
        # The native bundle owns the research lookup and any added tools.
        pass

    def task_prompt(self, question, native):
        # Skill descriptions are exposed by the runtime, including newly added assets.
        return ResearchBusiness.task_prompt(self, question, native)

    def active_skills(self, native):
        # Native skills load on demand. The old five-target runner asks the model to load every slot.
        return {}

    def lookup_evidence(self, native_events, workspace):
        evidence = []
        for row in native_events:
            if row["type"] != "tool_use" or row["part"]["state"]["status"] != "completed":
                continue
            try:
                value = json.loads(row["part"]["state"]["output"])
            except (TypeError, ValueError):
                continue
            if (isinstance(value, dict) and value.get("database_revision") == self.database_revision
                    and isinstance(value.get("records"), list)
                    and all(isinstance(record, dict) and isinstance(record.get("doi"), str)
                            for record in value["records"])):
                evidence.append(value)
        if not evidence:
            raise ValueError("No research result from the experiment's literature database")
        return evidence

    def failure_code(self, exc):
        if isinstance(exc, subprocess.TimeoutExpired):
            return "agent_timeout"
        if isinstance(exc, ValueError) and str(exc) in {"OpenCode reported a failed research run",
                                                       "No research result from the experiment's literature database"}:
            return "agent_error"
        return super().failure_code(exc)

    def runtime_command(self, args, workspace, config_dir, env, gateway_port):
        if not SANDBOX.is_file():
            raise RuntimeError("Native executable harness candidates require the local OpenCode filesystem sandbox")
        writable = [Path(env[key]).resolve() for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                                                         "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMPDIR")]
        # Read individual runtime dependencies and this claim only. Candidate code cannot alter the
        # loaded tree, model exchange log, local benchmark package, or the shared literature database.
        directories = [config_dir.resolve(), self.modules.resolve(), *writable,
                       Path("/System/Library"), Path("/System/Volumes/Preboot/Cryptexes"),
                       Path("/usr/lib"), Path("/usr/share"), Path("/private/var/db/timezone")]
        module_root = self.modules.resolve().parent
        files = [*workspace.resolve().parents, workspace.resolve(), *module_root.parents, module_root,
                 module_root / "package.json", module_root / "package-lock.json", self.binary.resolve(), self.database.resolve(),
                 (workspace / "harness" / RULE).resolve(), (workspace / "research-context.json").resolve(),
                 (workspace / "package.json").resolve(), (workspace / "package-lock.json").resolve(),
                 Path("/dev/null"), Path("/dev/urandom"), Path("/private/etc/hosts"), Path("/private/etc/localtime")]
        prefix = ['(version 1)', '(allow default)', '(deny file-read-data file-write* network*)',
                  f'(allow network-outbound (remote tcp "localhost:{gateway_port}"))']
        access = [f'(allow file-read-data (subpath {json.dumps(str(path))}))' for path in directories]
        access += [f'(allow file-read-data (literal {json.dumps(str(path))}))' for path in files]
        access += [f'(allow file-write* (subpath {json.dumps(str(path))}))' for path in writable]
        access += ['(allow file-write* (literal "/dev/null"))']
        return [str(SANDBOX), "-p", "\n".join([*prefix, *access]), *args]
