from collections.abc import Iterator
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import stat

import yaml

from .runtime.git import validate_git_user
from .runtime.process import validate_environment, validate_environment_name
from .state import get_entry_info, get_private_root


MAX_CONFIG_BYTES = 64 * 1024
BUILTIN_AGENTS = ("claude", "codex", "pi")
BUILTIN_IMAGES = ("ubuntu", *BUILTIN_AGENTS)
MANAGEMENT_VERBS = ("images", "profiles", "build", "cache", "ls", "ps", "shell", "stop", "rm")


def is_workspace_image(name: str) -> bool:
    return re.fullmatch(r"workspace-[0-9a-f]{48}", name) is not None


def image_source(name: str) -> str:
    if name in BUILTIN_IMAGES:
        return "builtin"
    return "workspace" if is_workspace_image(name) else "global"


def is_image_path(value: str) -> bool:
    path = Path(value)
    return path.anchor == "/" and ".." not in path.parts and not path.is_relative_to("/workspace")


def validate_user_name(name: str) -> None:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        raise ValueError(f"invalid name {name!a}: use up to 63 lowercase letters, digits and internal hyphens")
    if (name in MANAGEMENT_VERBS or name in BUILTIN_IMAGES or name.startswith("sbx-")
            or name == "workspace" or is_workspace_image(name)):
        raise ValueError(f"reserved name: {name!r}")


def validate_private_permissions(path: Path | str, info: os.stat_result) -> None:
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f"{path!s} must be owned by you and not writable by group or others")


def get_file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def open_private_directory(
    path: Path | str, parent: int | None = None, *, check_entries: bool = True,
) -> Iterator[int]:
    if parent is None and not Path(path).is_absolute():
        raise ValueError("HOME must be an absolute directory")
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        original = os.fstat(directory)
        validate_private_permissions(path, original)
        yield directory
        current = os.stat(path, dir_fd=parent, follow_symlinks=False)
        validate_private_permissions(path, current)
        if not os.path.samestat(original, current) or (
            check_entries and get_file_version(current) != get_file_version(original)
        ):
            raise ValueError(f"directory {path!s} changed during capture; retry")
    finally:
        os.close(directory)


class ConfigLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        event = self.peek_event()
        if event.anchor is not None or event.tag is not None:
            raise yaml.YAMLError("tags, anchors and aliases are not supported")
        node = super().compose_node(parent, index)
        if node.tag == "tag:yaml.org,2002:bool" and node.value not in ("true", "false"):
            raise yaml.YAMLError("expected true or false")
        # PyYAML can interpret a port mapping such as 1024:1 as a base-60 integer.
        if node.tag == "tag:yaml.org,2002:int" and not re.fullmatch(r"0|[1-9][0-9]*", node.value):
            raise yaml.YAMLError("expected a decimal integer")
        return node

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key, value in node.value:
            if key.tag != "tag:yaml.org,2002:str" or key.value in mapping:
                raise yaml.YAMLError("expected unique string keys")
            mapping[key.value] = self.construct_object(value, deep=deep)
        return mapping

    def get_single_data(self):
        # An empty file has no node; an explicit YAML null is not a mapping.
        node = self.get_single_node()
        return {} if node is None else self.construct_document(node)


def parse_network(policy: object, *, preserve_omissions: bool = False, is_saved_project: bool = False) -> dict:
    if not isinstance(policy, dict) or policy.keys() - {"default", "rules", "forward", "reverse"}:
        raise ValueError("expected a network mapping with only default, rules, forward and reverse")
    default = policy.get("default", "allow")
    if default not in ("allow", "deny"):
        raise ValueError("expected allow or deny for network.default")
    rules = policy.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError("expected a list for network.rules")
    seen = set()
    for index, rule in enumerate(rules, 1):
        if not isinstance(rule, dict) or len(rule) != 1 or rule.keys() - {"allow", "deny"}:
            raise ValueError(f"network rule {index}: expected only allow or deny; methods, paths and ports are unsupported")
        target, = rule.values()
        if not isinstance(target, str):
            raise ValueError(f"network rule {index}: expected an IPv4 string")
        try:
            address = IPv4Address(target)
        except ValueError:
            raise ValueError(f"network rule {index}: expected an exact IPv4 address; no hostnames or wildcards") from None
        # Match sbx-network's static exclusions. Other private networks can be reachable.
        if (address.is_loopback or address.is_link_local or address.is_multicast
                or address.packed[0] == 0 or target == "255.255.255.255"
                or (target.startswith("192.168.127.") and target != "192.168.127.1")):
            raise ValueError(f"network rule {index}: destination unreachable through the gateway")
        if target in seen:
            raise ValueError(f"network rule {index}: destination already matched by an earlier rule")
        seen.add(target)
    network = {"default": default, "rules": rules}
    for direction in ("forward", "reverse"):
        ports = policy.get(direction, [])
        if not isinstance(ports, list) or any(type(port) is not int or not 1024 <= port <= 65535 for port in ports):
            raise ValueError(f"network.{direction}: expected a list of integer TCP ports from 1024 to 65535")
        network[direction] = sorted(set(ports))
    # Older ports-only records could rely on -r to fit the wire limit. Always check the effective policy.
    if not is_saved_project or policy.keys() - {"forward", "reverse"}:
        encode_network_policy(network)
    # Saved Mac settings are complete; a project overrides only the fields it supplies.
    if preserve_omissions:
        return {key: network[key] for key in policy}
    return network


def encode_network_policy(network: dict) -> bytes:
    policy = {"default": network["default"], "rules": network["rules"]}
    if network["reverse"]:
        policy["reverse"] = network["reverse"]
    data = json.dumps(policy, separators=(",", ":")).encode()
    if len(data) > 64 * 1024:
        raise ValueError("network policy exceeds 64 KiB as JSON")
    return data


@dataclass(frozen=True)
class NetworkRequest:
    source: dict | None
    forward: list[int]
    reverse: list[int]
    project: dict = field(default_factory=dict)

    def snapshot(self, running: dict | None = None) -> dict:
        configured = {**(self.source or parse_network({})), **self.project}
        inherited = running["effective"] if running else configured
        effective = {
            **configured,
            "forward": sorted(set(self.forward)) if self.forward else inherited["forward"],
            "reverse": sorted(set(self.reverse)) if self.reverse else inherited["reverse"],
        }
        snapshot = {"source": self.source, "effective": effective}
        if self.project:
            snapshot["project"] = self.project
        return snapshot

    def project_grants(self) -> dict[str, list[int]]:
        grants = {}
        for direction, override in (("forward", self.forward), ("reverse", self.reverse)):
            if override or direction not in self.project:
                continue
            authorized = self.source[direction] if self.source else []
            extra = sorted(set(self.project[direction]).difference(authorized))
            if extra:
                grants[direction] = extra
        return grants

    def gateway_policy(self) -> bytes | None:
        effective = self.snapshot()["effective"]
        has_egress_policy = self.source is not None or "default" in self.project or "rules" in self.project
        if not has_egress_policy and not effective["reverse"]:
            return None
        return encode_network_policy(effective)


def is_network_snapshot(snapshot: object) -> bool:
    if not isinstance(snapshot, dict) or not {"source", "effective"} <= snapshot.keys():
        return False
    source, effective = snapshot["source"], snapshot["effective"]
    try:
        project = parse_network(snapshot.get("project", {}), preserve_omissions=True, is_saved_project=True)
        if source is not None and parse_network(source) != source:
            return False
        if parse_network(effective) != effective:
            return False
    except ValueError:
        return False
    return NetworkRequest(source, effective["forward"], effective["reverse"], project).snapshot() == snapshot


def parse_environment(entries: object) -> dict[str, str | None]:
    if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
        raise ValueError("expected a list of KEY or KEY=value strings for env")
    environment = {}
    for entry in entries:
        name, separator, value = entry.partition("=")
        if separator:
            validate_environment({name: value})
        else:
            validate_environment_name(name)
        if name in environment:
            raise ValueError(f"duplicate environment variable: {name}")
        environment[name] = value if separator else None
    return environment


def parse_yaml(data: bytes) -> object:
    try:
        return yaml.load(data.decode("utf-8"), Loader=ConfigLoader)
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
        raise ValueError("expected valid UTF-8 YAML with unique string keys and no tags or aliases") from None


def load_project_defaults(workspace: Path, identity: os.stat_result) -> dict:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        root = os.open(workspace, flags)
        stack.callback(os.close, root)
        if not os.path.samestat(os.fstat(root), identity):
            raise ValueError("workspace changed during capture; retry")
        try:
            directory = os.open(".sbx", flags, dir_fd=root)
        except FileNotFoundError:
            return {}
        stack.callback(os.close, directory)
        legacy = get_entry_info("config.yml", dir_fd=directory)
        info = get_entry_info("config.yaml", dir_fd=directory)
        if legacy is not None:
            if info is not None:
                raise ValueError("both .sbx/config.yml and .sbx/config.yaml exist; "
                                 "review them manually without overwriting either")
            if not stat.S_ISREG(legacy.st_mode) or legacy.st_nlink != 1:
                raise ValueError("inspect .sbx/config.yml manually; expected a regular file without links")
            raise ValueError("review .sbx/config.yml first. Guests could edit it in older versions, and its settings "
                             "can now grant host access. If you trust its contents, manually rename it to "
                             ".sbx/config.yaml without overwriting any file.")
        if info is None:
            return {}
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("expected a regular file without links")
        fd = os.open("config.yaml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            if get_file_version(os.fstat(fd)) != get_file_version(info):
                raise ValueError("file changed during capture; retry")
            data = file.read(MAX_CONFIG_BYTES + 1)
            if len(data) > MAX_CONFIG_BYTES:
                raise ValueError("file exceeds 64 KiB")
            if len(data) != info.st_size:
                raise ValueError("incomplete file; retry")
            defaults = parse_defaults(data, preserve_network_omissions=True)
        current = os.stat("config.yaml", dir_fd=directory, follow_symlinks=False)
        parent = os.stat(".sbx", dir_fd=root, follow_symlinks=False)
        if get_file_version(current) != get_file_version(info) or not os.path.samestat(parent, os.fstat(directory)):
            raise ValueError("file changed during capture; retry")
        return defaults


def parse_defaults(data: bytes, *, preserve_network_omissions: bool = False) -> dict:
    # Share capture uses the private file and directory checks in this module.
    from .workspace.shares import validate_share_settings

    defaults = parse_yaml(data)
    fields = ("default_image", "trust_host_cas", "network", "env", "git", "ssh", "claude", "codex", "share")
    if not isinstance(defaults, dict) or defaults.keys() - set(fields):
        raise ValueError(f"expected a mapping with only {', '.join(fields)}")
    validate_share_settings(defaults)
    if "network" in defaults:
        defaults["network"] = parse_network(defaults["network"], preserve_omissions=preserve_network_omissions)
    if "trust_host_cas" in defaults and not isinstance(defaults["trust_host_cas"], bool):
        raise ValueError("expected true or false for trust_host_cas")
    if "default_image" in defaults:
        image = defaults["default_image"]
        if not isinstance(image, str):
            raise ValueError("expected a string for default_image")
        if image not in BUILTIN_IMAGES:
            try:
                validate_user_name(image)
            except ValueError:
                raise ValueError("invalid name for default_image") from None
    if "env" in defaults:
        defaults["env"] = parse_environment(defaults["env"])
    if "git" in defaults:
        git = defaults["git"]
        if not isinstance(git, dict) or git.keys() - {"user"}:
            raise ValueError("expected a git mapping with only user")
        if "user" in git:
            validate_git_user(git["user"])
    return defaults


def merge_launch_defaults(host: dict, project: dict) -> dict:
    defaults = host | project
    # NetworkRequest needs the two sources separately to authorize project ports.
    defaults.pop("network", None)
    for section in ("ssh", "claude", "codex", "git"):
        defaults[section] = host.get(section, {}) | project.get(section, {})
    # An explicit empty list clears configured variables, unlike an omitted env.
    inherited = {} if project.get("env") == {} else host.get("env", {})
    defaults["env"] = inherited | project.get("env", {})
    return defaults


def load_defaults() -> dict:
    def open_file(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)

    with ExitStack() as stack:
        try:
            # Another first launch can create state/ while we read the defaults.
            root = stack.enter_context(open_private_directory(get_private_root(), check_entries=False))
            if get_entry_info("config.toml", dir_fd=root) is not None:
                raise ValueError("migrate ~/.sbx/config.toml manually without overwriting config.yaml, "
                                 "then move the old file aside")
            info = os.stat("config.yaml", dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            return {}
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("config.yaml must be a regular file without links")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("config.yaml must be owned by you and private; use chmod 600 ~/.sbx/config.yaml")
        version = get_file_version(info)
        with open("config.yaml", "rb", opener=open_file) as file:
            if get_file_version(os.fstat(file.fileno())) != version:
                raise ValueError("config.yaml changed during capture; retry")
            data = file.read(MAX_CONFIG_BYTES + 1)
            if len(data) > MAX_CONFIG_BYTES:
                raise ValueError("config.yaml exceeds 64 KiB")
            defaults = parse_defaults(data)
        current = os.stat("config.yaml", dir_fd=root, follow_symlinks=False)
        if get_file_version(current) != version:
            raise ValueError("config.yaml changed during capture; retry")
    return defaults
