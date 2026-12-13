"""Virtual NSPanel Lab — Nextion emulator (Milestone 0).

Emulates the Nextion display's *externally observable* behaviour over UART,
using an .HMI project as the display definition. It does NOT reimplement the
proprietary Nextion OS and does NOT execute arbitrary compiled .TFT images
(see PRD DISP-09/DISP-10).
"""

from .hmi import Hmi, Page, Component
from .nextion_core import NextionEmulator
from .nextion_tools_adapter import NextionToolsAdapter, project_from_hmi
from .uart_bridge import UartBridge, UartTap

__all__ = [
     "Hmi", "Page", "Component",
     "NextionEmulator", "NextionToolsAdapter", "project_from_hmi", "UartBridge",
     "UartTap",
]
