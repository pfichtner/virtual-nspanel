"""Minimal .HMI loader.

A Nextion .HMI is an editable source project: pages, components, resources and
display-side scripts. We model the subset the emulator needs to maintain state
and answer UART commands. The real NSPanel .HMI asset is not yet in the repo,
so a stand-in sample (hmi_sample.json) is used until it is obtained
(see README.milestone0.md).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field


@dataclass
class Component:
    name: str
    type: str = ""
    val: int = 0
    txt: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class Page:
    id: int
    name: str
    components: dict = field(default_factory=dict)    # name -> Component


class Hmi:
     # A loaded Nextion HMI project.

    def __init__(self, data):
        if not isinstance(data, dict):
            raise ValueError("HMI must be a JSON object")
        self.version = str(data.get("version", "1.0"))
        self.resolution = tuple(data.get("resolution", (480, 320)))
        self.pages = {}
        for p in data.get("pages", []):
            pid = int(p["id"])
            comps = {}
            for c in p.get("components", []):
                comps[c["name"]] = Component(
                    c["name"],
                    c.get("type", ""),
                    int(c.get("val", 0)),
                    c.get("txt", ""),
                    dict(c.get("extra", {})),
                 )
            self.pages[pid] = Page(pid, p.get("name", str(pid)), comps)
        if not self.pages:
            raise ValueError("HMI defines no pages")
        self.current = min(self.pages)

    @classmethod
    def load(cls, path):
        with open(path, "r", encoding="utf-8") as f:
            return cls(json.load(f))

    @classmethod
    def load_str(cls, s):
        return cls(json.loads(s))
