"""Desktop control for AI agents on native Wayland.

    from wayland_computer_use import Computer
    c = Computer()
    await c.click(640, 480)
    await c.type_text("привет")
"""

from .core import (
    BTN,
    KEYSYM,
    Computer,
    LinuxComputer,
    PortalInput,
    WindowsComputer,
    char_keysym,
    cli,
)

__all__ = [
    "BTN",
    "KEYSYM",
    "Computer",
    "LinuxComputer",
    "PortalInput",
    "WindowsComputer",
    "char_keysym",
    "cli",
]
__version__ = "0.1.0"
