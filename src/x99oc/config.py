"""Limits from /etc/x99oc.conf. Only the root helper's reading of it counts."""

import configparser
import os
import stat
from dataclasses import dataclass, fields, replace
from pathlib import Path

from .errors import ValidationError
from .limits import Limits

CONFIG = Path("/etc/x99oc.conf")


@dataclass(frozen=True)
class Config:
    limits: Limits = Limits()
    # The unit of the mailbox voltage target is not confirmed, so writing one is opt-in.
    allow_unverified_voltage_target: bool = False


def load(path: Path = CONFIG, require_root_owned: bool = True) -> Config:
    try:
        info = path.stat()
    except FileNotFoundError:
        return Config()
    if require_root_owned and (info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise ValidationError(f"{path} must be owned by root and writable only by root")
    parser = configparser.ConfigParser()
    try:
        parser.read_string(path.read_text(), os.fspath(path))
        limits = Limits()
        names = {f.name: type(getattr(limits, f.name)) for f in fields(Limits)}
        changes = {}
        for name, value in parser.items("limits") if parser.has_section("limits") else []:
            if name not in names:
                raise ValueError(f"unknown limit {name!r}")
            changes[name] = int(value) if names[name] is int else float(value)
        allow = parser.getboolean("voltage", "allow_unverified_target", fallback=False)
    except (configparser.Error, ValueError) as e:
        raise ValidationError(f"{path}: {e}") from e
    return Config(replace(limits, **changes), allow)
